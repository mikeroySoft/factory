"""Local issue URI routing, including a real OMP tool loop without GitHub auth."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from factory import config, dispatch, ticket_snapshot


class IssueSnapshotExtensionTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.snapshot = self.root / "issue.json"
        ticket_snapshot.write(self.snapshot, {
            "repo": "acme/widgets", "number": 7, "title": "Ticket body", "body": "Acceptance text",
            "fetched_at": "2026-12-10T12:00:00Z",
            "comments": [{"id": 7537429848, "body": "Factory PM: authorized the scoped change.",
                          "author": {"login": "pm"}, "fetched_at": "2026-12-10T12:00:00Z"}],
        })

    def test_only_snapshot_ticket_uris_route_locally_and_keep_selectors(self):
        runtime = shutil.which("node") or shutil.which("bun")
        if not runtime:
            self.skipTest("JavaScript runtime unavailable")
        script = self.root / "probe.mjs"
        script.write_text("""
import extension from """ + json.dumps(str(ticket_snapshot.EXTENSION)) + """;
let hook;
extension({on: (name, callback) => { if (name === 'tool_call') hook = callback; }});
const paths = ['issue://7', 'issue://acme/widgets/7', 'issue://7:raw:1-20',
               'issue://7?comments=0:1-20', 'issue://70', 'issue://other/repo/7'];
console.log(JSON.stringify(paths.map(path => hook({toolName: 'read', input: {path}})?.input.path ?? null)));
""")
        with dispatch.without_github({**os.environ, ticket_snapshot.ENV: str(self.snapshot)}) as env:
            result = subprocess.run([runtime, str(script)], env=env, capture_output=True, text=True, check=True)
        md = str(self.snapshot.with_suffix(".md"))
        self.assertEqual(json.loads(result.stdout), [md, md, md + ":raw:1-20", md + ":1-20", None, None])

    def test_real_omp_worker_reads_ruling_through_issue_uri_without_gh(self):
        omp = shutil.which("omp")
        if not omp:
            self.skipTest("OMP unavailable")
        # A deterministic in-process provider requests a real native read, with no
        # inference or provider network. The second turn records the tool's result.
        probe = self.root / "provider.mjs"
        seen = self.root / "seen.json"
        probe.write_text("""
import { AssistantMessageEventStream } from '@oh-my-pi/pi-ai';
import { writeFileSync } from 'node:fs';
export default function (pi) {
  let calls = 0;
  pi.registerProvider('snapshot-test', {
    baseUrl: 'http://127.0.0.1:1', apiKey: 'unused', api: 'snapshot-test-api',
    models: [{id:'local', name:'local', reasoning:false, input:['text'],
      cost:{input:0,output:0,cacheRead:0,cacheWrite:0}, contextWindow:1000000,maxTokens:4096}],
    streamSimple(model, context) {
      const stream = new AssistantMessageEventStream();
      const first = calls++ === 0;
      if (!first) writeFileSync(""" + json.dumps(str(seen)) + """, JSON.stringify(context.messages));
      const message = {role:'assistant', api:model.api, provider:model.provider, model:model.id,
        content:first ? [{type:'toolCall',id:'local-read',name:'read',arguments:{path:'issue://7'}}]
                      : [{type:'text',text:'done'}],
        usage:{input:0,output:0,cacheRead:0,cacheWrite:0,totalTokens:0,
          cost:{input:0,output:0,cacheRead:0,cacheWrite:0,total:0}},
        stopReason:first ? 'toolUse' : 'stop', timestamp:Date.now()};
      stream.push({type:'start',partial:message});
      if (first) {
        stream.push({type:'toolcall_start',contentIndex:0,partial:message});
        stream.push({type:'toolcall_end',contentIndex:0,toolCall:message.content[0],partial:message});
      } else {
        stream.push({type:'text_start',contentIndex:0,partial:message});
        stream.push({type:'text_delta',contentIndex:0,delta:'done',partial:message});
        stream.push({type:'text_end',contentIndex:0,content:'done',partial:message});
      }
      stream.push({type:'done',reason:message.stopReason,message}); stream.end(); return stream;
    }
  });
}
""")
        wt = self.root / "worktree"
        handoff = wt / ".factory/handoff-7.md"
        ticket_snapshot.write(handoff.with_name("issue-7.json"), json.loads(self.snapshot.read_text()))
        cfg = config.Config(self.root, "acme/widgets")
        dispatch.configure(cfg)
        overlay = self.root / "config.yml"
        overlay.write_text("memory:\n  enabled: false\nbrowser:\n  enabled: false\ncomputer:\n  enabled: false\n")
        command = [omp, "--no-session", "--no-extensions", "--extension", str(probe),
                   "--no-skills", "--no-rules", "--no-context-files", "--no-lsp", "--offline",
                   "--tools", "read", "--config", str(overlay), "--model", "snapshot-test/local",
                   "--max-time", "20s", "-p", "Read the ticket."]
        log = self.root / "worker.log"
        env = {"PI_CONFIG_DIR": str(self.root / "omp"), "PI_CODING_AGENT_DIR": str(self.root / "omp/agent"),
               "OMP_AUTH_BROKER_URL": "", "OMP_AUTH_BROKER_TOKEN": ""}
        env["TMPDIR"] = str(self.root)
        with mock.patch.object(dispatch, "_activity", return_value=()), \
                mock.patch.object(dispatch, "_watch", side_effect=lambda proc, *a: (proc.wait(timeout=30), None)[1]):
            code, fired = dispatch.run_worker(command, wt, log, handoff, env_overrides=env, journal=False)
        self.assertEqual((code, fired), (0, None), log.read_text())
        messages = json.loads(seen.read_text())
        results = [m for m in messages if m.get("role") == "toolResult"]
        self.assertTrue(results, messages)
        self.assertIn("Factory PM: authorized the scoped change.", json.dumps(results))
        self.assertIn("7537429848", json.dumps(results))
        self.assertFalse(any(m.get("isError") for m in results), results)

    def test_reviewer_gets_local_copy_and_empty_github_config(self):
        dispatch.configure(config.Config(self.root, "acme/widgets"))
        script = """
import os
from pathlib import Path
assert not list(Path(os.environ['GH_CONFIG_DIR']).iterdir())
assert not any(k in os.environ for k in ('GH_TOKEN', 'GITHUB_TOKEN'))
p = Path(os.environ['FACTORY_ISSUE_SNAPSHOT'])
assert p.parent == Path.cwd()
print(p.with_suffix('.md').read_text())
"""
        result = dispatch._run_reviewer([sys.executable, "-c", script], env_overrides={
            ticket_snapshot.ENV: str(self.snapshot), "GH_TOKEN": "dispatcher", "GITHUB_TOKEN": "dispatcher",
        })
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("7537429848", result.stdout)
        self.assertIn("Factory PM: authorized the scoped change.", result.stdout)


if __name__ == "__main__":
    unittest.main()
