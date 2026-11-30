"""OpenCode V2 smoke test against a local model stub; no credentials or network calls to a provider."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import unittest
from threading import Thread

from support import ROOT, Sandbox
from lib import workspace


@unittest.skipUnless(shutil.which('node'), 'Node.js is needed to simulate the OpenCode plugin callbacks')
class OpenCodeHookTests(Sandbox):
    def test_hooks_refresh_constraints_and_deliver_stop_without_a_new_turn(self):
        root = self.make_project()
        workspace.register_opencode(root, ROOT, {})
        source = (root / workspace.OPENCODE_PLUGIN).read_text().replace(
            'import { Plugin } from "@opencode/plugin"', 'const Plugin = { define: (plugin) => plugin }')
        module = self.base / 'plugin.mjs'
        module.write_text(source)
        constraints = root / 'agent-workspace/workers/test-owner/specs/constraints.md'
        constraints.parent.mkdir(parents=True)
        constraints.write_text('RULES-ONE')
        custom = root / 'agent-workspace/skills/custom'
        for path, code in {
            'sdd/welcome.py': 'print(\'{"systemMessage":"WELCOME"}\')\n',
            'notes/verify.py': 'import os, sys\nassert os.environ["AGENTDEV_CLIENT"] == "opencode"\n'
                               'print("NOTE-REQUIRED", file=sys.stderr)\nsys.exit(2)\n',
            'sdd/check_layout.py': 'import sys\nprint("LAYOUT-REQUIRED", file=sys.stderr)\nsys.exit(2)\n',
        }.items():
            script = custom / path
            script.parent.mkdir(parents=True, exist_ok=True)
            script.write_text(code)
        script = self.base / 'test.mjs'
        script.write_text('''
import assert from 'node:assert/strict'
import { writeFile } from 'node:fs/promises'
import plugin from './plugin.mjs'

const [directory, rules] = process.argv.slice(2)
const hooks = {}
let finish
const idle = new Promise((resolve) => { finish = resolve })
let consumed
const observedIdle = new Promise((resolve) => { consumed = resolve })
const close = await plugin.setup({
  location: { directory },
  session: {
    hook: async (name, callback) => { hooks[name] = callback },
    get: async () => ({}),
  },
  event: { subscribe: async function* ({ types }) {
    assert(types.includes('session.idle'))
    await idle
    const event = { type: 'session.idle', location: { directory }, data: { sessionID: 'test' } }
    yield event
    yield event // Duplicate idle notifications must not schedule a second check.
    consumed()
  } },
})
async function context(name) {
  const event = { sessionID: 'test', system: [] }
  await hooks[name](event)
  return event.system.map((part) => part.text).join('\\n')
}
const first = await context('context')
assert.match(first, /WELCOME/)
assert.match(first, /RULES-ONE/)
await writeFile(rules, 'RULES-TWO')
assert.match(await context('compaction'), /RULES-TWO/)
finish()
await observedIdle
const next = await context('context')
assert.match(next, /RULES-TWO/)
assert.doesNotMatch(next, /WELCOME|RULES-ONE/)
assert.equal(next.match(/NOTE-REQUIRED/g).length, 1)
assert.match(next, /LAYOUT-REQUIRED/)
assert.doesNotMatch(await context('context'), /NOTE-REQUIRED/)
close()
''')
        self.run_command(['node', script, root, constraints])


class Model(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        self.server.requests.append(request)
        response = {'id': 'fixture', 'model': 'fixture', 'object': 'chat.completion',
                    'choices': [{'index': 0, 'message': {'role': 'assistant', 'content': 'OK'},
                                 'finish_reason': 'stop'}]}
        if len(self.server.requests) == 1:
            response['choices'][0].update(finish_reason='tool_calls', message={
                'role': 'assistant', 'tool_calls': [{'index': 0, 'id': 'call_fixture', 'type': 'function',
                                                    'function': {'name': 'skill', 'arguments': '{"id":"fixture"}'}}],
            })
        self.send_response(200)
        if request.get('stream'):
            self.send_header('Content-Type', 'text/event-stream')
            self.end_headers()
            response['object'] = 'chat.completion.chunk'
            choice = response['choices'][0]
            choice['delta'] = choice.pop('message')
            self.wfile.write(f'data: {json.dumps(response)}\n\ndata: [DONE]\n\n'.encode())
        else:
            self.send_header('Content-Type', 'application/json')
            self.end_headers()
            self.wfile.write(json.dumps(response).encode())


@unittest.skipUnless(os.environ.get('AGENTDEV_TEST_OPENCODE') and shutil.which('opencode'),
                     'set AGENTDEV_TEST_OPENCODE=1 to test with the installed OpenCode V2')
class OpenCodeSmokeTests(Sandbox):
    def setUp(self):
        super().setUp()
        self.root = self.make_project()
        self.env = {k: v for k, v in self.env.items() if not k.startswith(('OPENCODE_', 'BUN_'))}
        self.env.update({key: str(self.base / key) for key in
                         ('HOME', 'XDG_CONFIG_HOME', 'XDG_CACHE_HOME', 'XDG_DATA_HOME', 'XDG_STATE_HOME')})
        server = ThreadingHTTPServer(('127.0.0.1', 0), Model)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        Thread(target=server.serve_forever, daemon=True).start()
        self.requests = server.requests = []
        provider = {'name': 'Fixture', 'package': '@opencode/ai/providers/openai-compatible',
                    'settings': {'baseURL': f'http://127.0.0.1:{server.server_port}/v1', 'apiKey': 'fixture'},
                    'models': {'fixture': {'name': 'Fixture', 'limit': {'context': 32000, 'output': 1024}}}}
        (self.root / 'opencode.json').write_text(json.dumps({
            'model': 'fixture/fixture', 'providers': {'fixture': provider}, 'update': 'disable'}))

    def custom(self, name, code):
        path = self.root / 'agent-workspace/skills/custom' / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('import os, sys\nassert os.environ["AGENTDEV_CLIENT"] == "opencode"\n' + code)

    def test_plugin_and_skill_loaded_before_model_request(self):
        root = self.root
        subdir = root / 'nested'
        subdir.mkdir()
        self.env['PWD'] = str(subdir)
        self.custom('sdd/welcome.py', 'print(\'{"systemMessage":"WELCOME-FIXTURE"}\')\n')
        workspace.register_opencode(root, ROOT, {})
        constraints = root / 'agent-workspace/workers/test-owner/specs/constraints.md'
        constraints.parent.mkdir(parents=True)
        constraints.write_text('PERSONAL-FIXTURE-ONE')
        installed = root / 'agent-workspace/skills/custom/fixture'
        installed.mkdir()
        (installed / 'SKILL.md').write_text('---\nname: fixture\ndescription: CUSTOM-SKILL-FIXTURE\n---\nCUSTOM-SKILL-BODY\n')
        workspace.link_or_copy(root / '.agents/skills/fixture', installed, {})
        result = self.run_command(['opencode', '--standalone', 'run', '-m', 'fixture/fixture',
                                   '--title', 'Fixture', 'Test @fixture'], cwd=subdir)
        self.assertTrue(self.requests, result.stdout + result.stderr)
        body = json.dumps(self.requests, ensure_ascii=False)
        for text in ('WELCOME-FIXTURE', 'PERSONAL-FIXTURE-ONE', 'CUSTOM-SKILL-FIXTURE', 'CUSTOM-SKILL-BODY'):
            self.assertTrue(text in body, f'Model request did not include {text}')
        self.assertEqual(len(self.requests), 2)


if __name__ == '__main__':
    unittest.main()
