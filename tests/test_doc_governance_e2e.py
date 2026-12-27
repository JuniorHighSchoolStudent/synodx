"""End-to-end coverage for governed document bindings, catalog, and lifecycle."""

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

try:
    from synodx.interfaces.governance.arch_layer_catalog import all_architecture_design_refs, audit_architecture_catalog_and_imports, classify_module_name
    from synodx.interfaces.governance.collaboration_doc_governance import DocGovernanceError
    from synodx.interfaces.governance.doc_truth_auditor import audit_code_doc_bindings, compute_code_binding_digest
    CORE_ERROR = None
except Exception as exc:
    CORE_ERROR = exc

try:
    from synodx.storage.fencing.fenced_workspace_commit import FencedEpochCoordinator
    from synodx.interfaces.governance.governed_doc_lifecycle import apply_doc_amendment, propose_doc_amendment
    from synodx.policy.config.layered_config_manager import PROJECT_COOP_CONFIG_SCHEMA, _canonical_digest, load_effective_config
    WAL_ERROR = None
except Exception as exc:
    WAL_ERROR = exc

DOC_V1 = ('# Design Doc\n\n## Overview\n\nInitial overview text.\n\n'
         '## API\n\nStable API description.\n')
REPLACEMENT_ONE = '## Overview\n\nRevised overview one.\n'
REPLACEMENT_TWO = '## Overview\n\nRevised overview two with detail.\n'
RUNTIME_V1 = 'def run(payload):\n    return payload\n'
RUNTIME_V2 = 'def run(payload):\n    return payload, len(payload)\n'
WAL_SKIP = 'requires an available Win32 NTFS fencing module'


@unittest.skipIf(CORE_ERROR is not None, f'core modules unavailable: {CORE_ERROR}')
class DocGovernanceE2ETest(unittest.TestCase):

    def setUp(self):
        self.base = Path(tempfile.mkdtemp(prefix='doc-e2e-'))
        self.root = self.base / 'ws'
        (self.root / 'docs').mkdir(parents=True)
        (self.root / 'synodx').mkdir()
        self.journal = self.base / 'journal'
        self.journal.mkdir()
        self.doc = self.root / 'docs' / 'design.md'
        self.code = self.root / 'synodx' / 'runtime' / 'execution' / 'runtime.py'
        self.code.parent.mkdir(parents=True, exist_ok=True)
        self.doc.write_bytes(DOC_V1.encode('utf-8'))
        self.code.write_bytes(RUNTIME_V1.encode('utf-8'))

    def tearDown(self):
        shutil.rmtree(self.base, ignore_errors=True)

    def _sha(self, path):
        return hashlib.sha256(path.read_bytes()).hexdigest()

    def _binding(self, doc_sha=None):
        return {'schema': 'governed-doc-code-bindings/1', 'documents': [{
            'doc_slot': 'design', 'path': 'docs/design.md',
            'owner_role': 'doc-owner',
            'doc_sha256': doc_sha or self._sha(self.doc),
            'required_headings': ['## Overview', '## API'],
            'bound_code_paths': ['synodx/runtime/execution/runtime.py'],
            'bound_code_digest': compute_code_binding_digest(
                self.root, ['synodx/runtime/execution/runtime.py']),
        }]}

    def _pin(self):
        return {'pin_owner_id': 'pin-owner-1', 'path': 'docs/design.md',
                'sha256': self._sha(self.doc),
                'exit_condition': 'release-approved'}

    def _proposal(self, active_pins=(), replacement=REPLACEMENT_ONE):
        return propose_doc_amendment(
            root=self.root, doc_slot='design', rel_path='docs/design.md',
            owner_role='doc-owner', author_family='family-a',
            rationale='tighten the overview section',
            section_heading='## Overview', section_replacement=replacement,
            bound_code_paths=['synodx/runtime/execution/runtime.py'],
            required_headings=['## Overview', '## API'],
            active_pins=active_pins)

    def _receipts(self, digest):
        reviews = [{'proposal_digest': digest, 'verdict': 'PASS',
                    'origin_family': f'family-{name}', 'blocking_findings': (),
                    'capability_tier': 'tier_s1'}
                   for name in ('b', 'c', 'd')]
        supers = [{'proposal_digest': digest, 'decision': 'SUPPORT',
                   'origin_family': f'family-{name}', 'blocking_findings': (),
                   'capability_tier': 'tier_s1'}
                  for name in ('e', 'f')]
        return reviews, supers

    def _apply(self, proposal, pins=(), config_view=None):
        reviews, supers = self._receipts(proposal['proposal_digest'])
        arguments = dict(root=self.root, journal_dir=self.journal, proposal=proposal,
                         review_receipts=reviews, supervision_receipts=supers,
                         active_pins=pins)
        if config_view is not None:
            arguments['config_view'] = config_view
        return apply_doc_amendment(**arguments)

    def _config_view(self, reviewers, supervisors):
        project_path = self.root / 'coordination' / 'project-config.json'
        project_path.parent.mkdir(parents=True, exist_ok=True)
        project_path.write_text(json.dumps({
            'schema': PROJECT_COOP_CONFIG_SCHEMA,
            'quorum_min_reviewers': reviewers,
            'quorum_min_supervisors': supervisors,
        }, sort_keys=True), encoding='utf-8')
        return load_effective_config(self.root, global_config_path=self.base / 'isolated-global.json')

    def _write_cli_json(self, name, payload):
        path = self.base / name
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
        return path

    def _run_cli_docs_apply(self, proposal_path, reviews_path,
                            supervisions_path, output_path):
        isolated_home = self.base / 'isolated-home'
        isolated_home.mkdir(parents=True, exist_ok=True)
        env = dict(os.environ)
        env['HOME'] = str(isolated_home)
        env['USERPROFILE'] = str(isolated_home)
        command = [
            sys.executable, '-B', '-m', 'synodx', 'docs', 'apply',
            '--root', str(self.root), '--proposal', str(proposal_path),
            '--reviews', str(reviews_path),
            '--supervisions', str(supervisions_path),
            '--journal-dir', str(self.journal), '--output', str(output_path),
        ]
        completed = subprocess.run(
            command, cwd=Path(__file__).resolve().parents[1], env=env,
            capture_output=True, text=True, timeout=120)
        result = json.loads(output_path.read_text(encoding='utf-8'))
        return completed, result

    def test_binding_manifest_tracks_code_drift(self):
        manifest = self._binding()
        self.assertTrue(audit_code_doc_bindings(self.root, manifest)['aligned'])
        self.code.write_bytes(RUNTIME_V2.encode('utf-8'))
        drifted = audit_code_doc_bindings(self.root, manifest)
        self.assertFalse(drifted['aligned'])
        self.assertIn('stale_doc_for_code_change',
                      [item['code'] for item in drifted['violations']])
        refreshed = audit_code_doc_bindings(self.root, self._binding())
        self.assertTrue(refreshed['aligned'])

    @unittest.skipIf(WAL_ERROR is not None or os.name != 'nt', WAL_SKIP)
    def test_pinned_amendment_stages_successor_then_writes(self):
        self.code.write_bytes(RUNTIME_V2.encode('utf-8'))
        proposal = self._proposal(active_pins=[self._pin()])
        self.assertEqual(proposal['gate_decision'],
                         'in_place_blocked_stage_successor')
        with self.assertRaises(DocGovernanceError) as caught:
            self._apply(proposal, pins=[self._pin()])
        self.assertEqual(caught.exception.code, 'blocked_by_active_pin')
        applied = self._apply(proposal)
        self.assertEqual(applied['applied_sha256'], self._sha(self.doc))
        self.assertIn('Revised overview one.',
                      self.doc.read_text(encoding='utf-8'))
        audit = audit_code_doc_bindings(
            self.root, self._binding(applied['applied_sha256']))
        self.assertTrue(audit['aligned'])

    @unittest.skipIf(WAL_ERROR is not None or os.name != 'nt', WAL_SKIP)
    def test_two_amendments_reuse_same_wal_journal(self):
        first = self._apply(self._proposal())
        second = self._apply(self._proposal(replacement=REPLACEMENT_TWO))
        self.assertNotEqual(first['applied_sha256'], second['applied_sha256'])
        self.assertEqual(second['applied_sha256'], self._sha(self.doc))
        intents = {first['wal_intent_id'], second['wal_intent_id']}
        self.assertEqual(len(intents), 2)
        text = self.doc.read_text(encoding='utf-8')
        self.assertIn('Revised overview two with detail.', text)

    @unittest.skipIf(WAL_ERROR is not None or os.name != 'nt', WAL_SKIP)
    def test_wal_epochs_advance_across_sequential_writes(self):
        coord = FencedEpochCoordinator(journal_dir=self.journal)
        work_ref = 'doc-amend-design-shared'
        observed = []
        for marker in ('one', 'two'):
            claim = f'claim-{marker}'
            epoch = coord.reserve_next_inactive_epoch(work_ref, claim)
            body = f'# Design Doc\n\n## Overview\n\n{marker}\n'.encode('utf-8')
            result = coord.write_file(
                self.root, self.journal, work_ref=work_ref, claim_id=claim,
                epoch=epoch, rel_path='docs/design.md', content_bytes=body)
            coord.revoke_token(work_ref, qualified_stop_proven=True)
            observed.append((epoch, result['epoch']))
        self.assertEqual([item[0] for item in observed], [1, 2])
        self.assertEqual([item[1] for item in observed], [1, 2])
        self.assertEqual(self.doc.read_bytes(),
                         b'# Design Doc\n\n## Overview\n\ntwo\n')

    def test_architecture_catalog_maps_runtime_layer(self):
        self.assertEqual(classify_module_name('runtime'),
                         '1_runtime_discovery_and_adapters')
        self.assertEqual(classify_module_name('governed_doc_lifecycle'),
                         '6_doc_governance_and_interfaces')
        self.assertTrue(all_architecture_design_refs())
        report = audit_architecture_catalog_and_imports(self.root)
        self.assertEqual(report['total_modules'], 1)
        mapped = [layer['layer_id'] for layer in report['layers']
                  if layer['module_count']]
        self.assertEqual(mapped, ['1_runtime_discovery_and_adapters'])
        self.assertTrue(report['aligned'])

    @unittest.skipIf(WAL_ERROR is not None or os.name != 'nt', WAL_SKIP)
    def test_project_config_view_two_plus_one_apply_writes_real_doc(self):
        view = self._config_view(reviewers=2, supervisors=1)
        self.assertEqual(view['effective']['quorum_min_reviewers'], 2)
        self.assertEqual(view['effective']['quorum_min_supervisors'], 1)
        proposal = self._proposal()
        reviews, supers = self._receipts(proposal['proposal_digest'])
        applied = apply_doc_amendment(
            root=self.root, journal_dir=self.journal, proposal=proposal,
            review_receipts=reviews[:2], supervision_receipts=supers[:1],
            config_view=view)
        self.assertEqual(applied['applied_sha256'], self._sha(self.doc))
        self.assertIn('Revised overview one.', self.doc.read_text(encoding='utf-8'))
        self.assertEqual(len(applied['quorum']['reviewer_families']), 2)
        self.assertEqual(len(applied['quorum']['supervisor_families']), 1)
        audit = audit_code_doc_bindings(self.root, self._binding(applied['applied_sha256']))
        self.assertTrue(audit['aligned'])

    def test_config_view_shortfall_and_forged_digest_block_real_apply(self):
        view = self._config_view(reviewers=2, supervisors=1)
        proposal = self._proposal()
        reviews, supers = self._receipts(proposal['proposal_digest'])
        with self.assertRaises(DocGovernanceError) as caught:
            apply_doc_amendment(
                root=self.root, journal_dir=self.journal, proposal=proposal,
                review_receipts=reviews[:1], supervision_receipts=supers[:1],
                config_view=view)
        self.assertEqual(caught.exception.code, 'quorum_not_satisfied')
        with self.assertRaises(DocGovernanceError):
            apply_doc_amendment(
                root=self.root, journal_dir=self.journal, proposal=proposal,
                review_receipts=reviews[:2], supervision_receipts=supers[:1],
                config_view=dict(view, effective_digest='0' * 64))
        self.assertEqual(self.doc.read_bytes(), DOC_V1.encode('utf-8'))

    def test_real_cli_docs_apply_uses_effective_two_plus_one_quorum(self):
        view = self._config_view(reviewers=2, supervisors=1)
        self.assertEqual(view['effective']['quorum_min_reviewers'], 2)
        self.assertEqual(view['effective']['quorum_min_supervisors'], 1)
        proposal = self._proposal()
        reviews, supers = self._receipts(proposal['proposal_digest'])
        proposal_path = self._write_cli_json('cli-proposal.json', proposal)

        short_reviews = self._write_cli_json('cli-reviews-short.json', reviews[:1])
        short_supers = self._write_cli_json('cli-supervisions-short.json', supers[:1])
        short_output = self.base / 'cli-output-short.json'
        completed, result = self._run_cli_docs_apply(
            proposal_path, short_reviews, short_supers, short_output)
        self.assertEqual(completed.returncode, 1, completed.stdout + completed.stderr)
        self.assertEqual(result['status'], 'rejected')
        self.assertEqual(result['code'], 'quorum_not_satisfied')
        self.assertEqual(self.doc.read_bytes(), DOC_V1.encode('utf-8'))

        downgraded = [dict(reviews[0], quorum_min_reviewers=1,
                           quorum_min_supervisors=1, declared_seats=1)]
        forged_reviews = self._write_cli_json('cli-reviews-forged.json', downgraded)
        forged_output = self.base / 'cli-output-forged.json'
        completed, result = self._run_cli_docs_apply(
            proposal_path, forged_reviews, short_supers, forged_output)
        self.assertEqual(completed.returncode, 1, completed.stdout + completed.stderr)
        self.assertEqual(result['status'], 'rejected')
        self.assertEqual(result['code'], 'quorum_not_satisfied')
        self.assertEqual(self.doc.read_bytes(), DOC_V1.encode('utf-8'))

        ok_reviews = self._write_cli_json('cli-reviews-ok.json', reviews[:2])
        ok_supers = self._write_cli_json('cli-supervisions-ok.json', supers[:1])
        ok_output = self.base / 'cli-output-ok.json'
        completed, result = self._run_cli_docs_apply(
            proposal_path, ok_reviews, ok_supers, ok_output)
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        self.assertEqual(result['applied_sha256'], self._sha(self.doc))
        self.assertEqual(len(result['quorum']['reviewer_families']), 2)
        self.assertEqual(len(result['quorum']['supervisor_families']), 1)
        self.assertIn('Revised overview one.', self.doc.read_text(encoding='utf-8'))

    def _run_docs_apply_cli(self, *, root_args, cwd, output_path,
                            proposal_path, reviews_path, supervisions_path):
        """Run the real docs-apply CLI with a configurable root argument and cwd."""
        repo_root = Path(__file__).resolve().parents[1]
        isolated_home = self.base / 'isolated-home'
        isolated_home.mkdir(parents=True, exist_ok=True)
        env = dict(os.environ)
        env['HOME'] = str(isolated_home)
        env['USERPROFILE'] = str(isolated_home)
        env['PYTHONPATH'] = str(repo_root) + os.pathsep + env.get('PYTHONPATH', '')
        command = [
            sys.executable, '-B', '-m', 'synodx', 'docs', 'apply',
            *root_args,
            '--proposal', str(proposal_path), '--reviews', str(reviews_path),
            '--supervisions', str(supervisions_path),
            '--journal-dir', str(self.journal), '--output', str(output_path),
        ]
        completed = subprocess.run(
            command, cwd=str(cwd), env=env, capture_output=True, text=True,
            timeout=120)
        result = (json.loads(output_path.read_text(encoding='utf-8'))
                  if output_path.is_file() else None)
        return completed, result

    def test_real_cli_docs_apply_rejects_explicit_empty_root(self):
        view = self._config_view(reviewers=2, supervisors=1)
        self.assertEqual(view['effective']['quorum_min_reviewers'], 2)
        self.assertEqual(view['effective']['quorum_min_supervisors'], 1)
        proposal = self._proposal()
        reviews, supers = self._receipts(proposal['proposal_digest'])
        proposal_path = self._write_cli_json('empty-root-proposal.json', proposal)
        reviews_path = self._write_cli_json('empty-root-reviews.json', reviews[:2])
        supers_path = self._write_cli_json('empty-root-supers.json', supers[:1])
        original_doc = self.doc.read_bytes()

        # 所有 CLI 调用都在隔离临时项目 cwd 启动：仓库自身绝不作为 docs apply 写目标。
        # 真实模块加载仍经 _run_docs_apply_cli 注入的 PYTHONPATH（指向仓库源码）。
        # 显式 --root '' 必须被拒绝：其余参数全部合法，拒绝只能来自空根本身。
        empty_output = self.base / 'empty-root-output.json'
        completed, result = self._run_docs_apply_cli(
            root_args=['--root', ''], cwd=self.root, output_path=empty_output,
            proposal_path=proposal_path, reviews_path=reviews_path,
            supervisions_path=supers_path)
        self.assertNotEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        self.assertIsNotNone(result, 'CLI 必须输出结构化拒绝结果，而非无输出失败')
        self.assertEqual(result['status'], 'rejected')
        self.assertIn('root', str(result.get('code', '')).lower())
        # 无越权写入：隔离临时项目文档作未改对照，必须保持原样。
        self.assertEqual(self.doc.read_bytes(), original_doc)

        # 正对照：同样输入、同一 cwd 换成合法根应成功，证明拒绝不是无关输入错误造成。
        ok_output = self.base / 'empty-root-ok-output.json'
        completed, result = self._run_docs_apply_cli(
            root_args=['--root', str(self.root)], cwd=self.root,
            output_path=ok_output, proposal_path=proposal_path,
            reviews_path=reviews_path, supervisions_path=supers_path)
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        self.assertEqual(result['applied_sha256'], self._sha(self.doc))
        self.assertIn('Revised overview one.', self.doc.read_text(encoding='utf-8'))

    def test_real_cli_docs_apply_default_root_uses_cwd_authoritative_config(self):
        self._config_view(reviewers=2, supervisors=1)
        proposal = self._proposal()
        reviews, supers = self._receipts(proposal['proposal_digest'])
        proposal_path = self._write_cli_json('cwd-root-proposal.json', proposal)
        reviews_path = self._write_cli_json('cwd-root-reviews.json', reviews[:2])
        supers_path = self._write_cli_json('cwd-root-supers.json', supers[:1])
        original_doc = self.doc.read_bytes()

        # 缺省 --root：根必须由 cwd 的权威配置解析，cwd 项目的 2+1 应通过。
        output = self.base / 'cwd-root-output.json'
        completed, result = self._run_docs_apply_cli(
            root_args=[], cwd=self.root, output_path=output,
            proposal_path=proposal_path, reviews_path=reviews_path,
            supervisions_path=supers_path)
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        self.assertEqual(result['applied_sha256'], self._sha(self.doc))
        self.assertEqual(len(result['quorum']['reviewer_families']), 2)
        self.assertEqual(len(result['quorum']['supervisor_families']), 1)
        self.assertIn('Revised overview one.', self.doc.read_text(encoding='utf-8'))

        # 同一 cwd 把权威配置抬高到 3+2 后，2+1 不应再被接受，
        # 证明门槛来自 cwd 权威配置而非硬编码默认值。
        self.doc.write_bytes(original_doc)
        self._config_view(reviewers=3, supervisors=2)
        tightened = self.base / 'cwd-root-tightened-output.json'
        completed, result = self._run_docs_apply_cli(
            root_args=[], cwd=self.root, output_path=tightened,
            proposal_path=proposal_path, reviews_path=reviews_path,
            supervisions_path=supers_path)
        self.assertNotEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        self.assertEqual(result['status'], 'rejected')
        self.assertEqual(result['code'], 'quorum_not_satisfied')
        self.assertEqual(self.doc.read_bytes(), original_doc)

    def test_real_cli_project_status_rejects_explicit_empty_root(self):
        from tests.test_collaboration_doc_and_status_projector import capability, item

        view = self._config_view(reviewers=2, supervisors=1)
        doc_refs = {'design': {'path': str(self.doc), 'sha256': self._sha(self.doc),
                               'owner_role': 'doc-owner'}}
        # 有效载荷：不提供 config_view，门槛由 --root 的权威配置解析。
        # 结构参考 test_collaboration_doc_and_status_projector 的 project/refs：
        # capabilities/roadmap_items 用可投影的合法值，doc_refs 指向隔离文档。
        # 若把 config_view 塞入 JSON，CLI 会按无效输入字段正确拒绝，正对照将无法建立。
        payload = {'project_id': 'doc-e2e', 'recorded_at': '2026-01-01',
                   'capabilities': [capability()], 'roadmap_items': [item('first')],
                   'doc_refs': doc_refs}
        input_path = self._write_cli_json('status-input.json', payload)
        repo_root = Path(__file__).resolve().parents[1]
        isolated_home = self.base / 'isolated-home'
        isolated_home.mkdir(parents=True, exist_ok=True)
        env = dict(os.environ)
        env['HOME'] = str(isolated_home)
        env['USERPROFILE'] = str(isolated_home)
        env['PYTHONPATH'] = str(repo_root) + os.pathsep + env.get('PYTHONPATH', '')

        json_out = self.base / 'status-output.json'
        md_out = self.base / 'status-output.md'

        def run(root_args, input_file=None, output_json=None, output_md=None):
            command = [sys.executable, '-B', '-m', 'synodx', 'project-status',
                       *root_args, '--input', str(input_file or input_path),
                       '--format', 'json',
                       '--output-json', str(output_json or json_out),
                       '--output-md', str(output_md or md_out)]
            # 空根负例与正例都在隔离临时项目 cwd 启动；真实模块经上方 PYTHONPATH 加载。
            return subprocess.run(
                command, cwd=str(self.root), env=env, capture_output=True,
                text=True, timeout=120)

        def rejection_from(completed):
            for text in (completed.stdout, completed.stderr):
                try:
                    candidate = json.loads(text)
                except (ValueError, TypeError):
                    continue
                if isinstance(candidate, dict) and candidate.get('status') == 'rejected':
                    return candidate
            return None

        # 显式 --root '' 必须被拒绝：其余参数全部合法，拒绝只能来自空根本身。
        empty = run(['--root', ''])
        self.assertNotEqual(empty.returncode, 0, empty.stdout + empty.stderr)
        rejection = rejection_from(empty)
        self.assertIsNotNone(rejection, 'project-status 必须输出结构化拒绝结果')
        self.assertIn('root', str(rejection.get('code', '')).lower())
        # 无越权写入：拒绝不得产出任何投影文件。
        self.assertFalse(json_out.exists())
        self.assertFalse(md_out.exists())

        # 正对照：同样输入、同一 cwd 换成合法根应成功，证明拒绝不是无关输入错误造成。
        ok = run(['--root', str(self.root)])
        self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)
        self.assertRegex(json.loads(ok.stdout)['projection_digest'], r'^[0-9a-f]{64}$')
        self.assertTrue(json_out.exists())
        self.assertTrue(md_out.exists())

        # 单独负例：合法根下自报低席 config_view 不得被采信，CLI 必须拒绝且无新投影。
        # 用权威视图克隆出 1+1 的自报席位并按正确摘要重算，使伪造视图内部自洽；
        # 门槛只可由 --root 的权威配置解析，输入中的 config_view 一律拒绝。
        low_effective = dict(view['effective'], quorum_min_reviewers=1,
                             quorum_min_supervisors=1)
        low_seat_view = dict(
            view, effective=low_effective,
            effective_digest=_canonical_digest(low_effective))
        forged_payload = dict(payload, config_view=low_seat_view)
        forged_input = self._write_cli_json('status-forged-input.json', forged_payload)
        forged_json = self.base / 'status-forged-output.json'
        forged_md = self.base / 'status-forged-output.md'
        forged = run(['--root', str(self.root)], input_file=forged_input,
                     output_json=forged_json, output_md=forged_md)
        self.assertNotEqual(forged.returncode, 0, forged.stdout + forged.stderr)
        forged_rejection = rejection_from(forged)
        self.assertIsNotNone(forged_rejection, '自报 config_view 必须被结构化拒绝')
        self.assertFalse(forged_json.exists(), '拒绝不得产出任何投影文件')
        self.assertFalse(forged_md.exists(), '拒绝不得产出任何投影文件')
