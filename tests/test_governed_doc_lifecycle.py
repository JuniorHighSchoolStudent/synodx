import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from synodx.interfaces.governance.collaboration_doc_governance import DocGovernanceError
from synodx.interfaces.governance.governed_doc_lifecycle import APPLIED_SCHEMA, apply_doc_amendment, propose_doc_amendment, replace_markdown_section, verify_doc_amendment_quorum
from synodx.policy.config.layered_config_manager import GLOBAL_USER_CONFIG_SCHEMA, PROJECT_COOP_CONFIG_SCHEMA, _canonical_digest, compute_effective_governance_policy_digest, default_project_config_path, load_effective_config


def _write_layer(path, schema, body):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(dict(body, schema=schema), sort_keys=True),
                    encoding='utf-8')


def _config_view(root, *, reviewers=None, supervisors=None,
                 global_reviewers=None, global_supervisors=None):
    """Build an isolated layered config view without touching real config.

    A global layer is only written when a global override is requested, and a
    project layer is only written when a project override is requested. Both
    paths are passed explicitly so the real user config is never read.
    """
    root = Path(root)
    global_path = root / 'isolated-global.json'
    project_path = default_project_config_path(root)
    if global_reviewers is not None or global_supervisors is not None:
        body = {}
        if global_reviewers is not None:
            body['quorum_min_reviewers'] = global_reviewers
        if global_supervisors is not None:
            body['quorum_min_supervisors'] = global_supervisors
        _write_layer(global_path, GLOBAL_USER_CONFIG_SCHEMA, body)
    if reviewers is not None or supervisors is not None:
        body = {}
        if reviewers is not None:
            body['quorum_min_reviewers'] = reviewers
        if supervisors is not None:
            body['quorum_min_supervisors'] = supervisors
        _write_layer(project_path, PROJECT_COOP_CONFIG_SCHEMA, body)
    return load_effective_config(root, global_config_path=global_path,
                                 project_config_path=project_path)


class GovernedDocLifecycleTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / 'workspace'
        self.root.mkdir()
        self.journal = Path(temporary.name) / 'journal'
        self.doc = self.root / 'design.md'
        self.doc.write_bytes(b'# Design\r\n\r\n## Scope\r\nold\r\n\r\n## Next\r\nkeep\r\n')
        self.code = self.root / 'logic.py'
        self.code.write_bytes(b'value = 1\n')

    def proposal(self, **overrides):
        arguments = dict(root=self.root, doc_slot='design', rel_path='design.md',
                         owner_role='maintainer', author_family=' Family-Alpha ',
                         rationale=' Clarify scope ', section_heading='## Scope',
                         section_replacement='## Scope\nnew', required_headings=['next'])
        arguments.update(overrides)
        return propose_doc_amendment(**arguments)

    def receipts(self, proposal):
        digest = proposal['proposal_digest']
        reviews = [dict(proposal_digest=digest, verdict='PASS', origin_family=family,
                        capability_tier='tier_s1')
                   for family in ('family-beta', 'family-gamma', 'family-delta')]
        supervisors = [dict(proposal_digest=digest, decision='SUPPORT', origin_family=family,
                            capability_tier='tier_s1')
                       for family in ('family-epsilon', 'family-zeta')]
        return reviews, supervisors

    def apply(self, proposal, **overrides):
        reviews, supervisors = self.receipts(proposal)
        arguments = dict(root=self.root, journal_dir=self.journal, proposal=proposal,
                         review_receipts=reviews, supervision_receipts=supervisors)
        arguments.update(overrides)
        return apply_doc_amendment(**arguments)

    def assert_code(self, code, function, *args, **kwargs):
        with self.assertRaises(DocGovernanceError) as caught:
            function(*args, **kwargs)
        self.assertEqual(caught.exception.code, code)

    def pin(self):
        return dict(pin_owner_id='task-a', path='design.md',
                    sha256=hashlib.sha256(self.doc.read_bytes()).hexdigest(),
                    exit_condition='task accepted')

    def test_section_replacement_preserves_neighbors_and_nested_boundary(self):
        source = '# Design\r\nintro\r\n## Scope\r\nold\r\n### Detail\r\nold detail\r\n## Next\r\nkeep\r\n'
        result = replace_markdown_section(source, '## Scope', '## Scope\r\nnew\r\n')
        self.assertEqual(result, '# Design\nintro\n## Scope\nnew\n\n## Next\nkeep\n')

    def test_section_ignores_fenced_headings(self):
        for marker in ('```', '~~~~'):
            with self.subTest(marker=marker):
                source = f'{marker}\n## Scope\n{marker}\n## Scope\nold\n## Next\nkeep\n'
                result = replace_markdown_section(source, '## Scope', '## Scope\nnew')
                self.assertEqual(result, f'{marker}\n## Scope\n{marker}\n## Scope\nnew\n\n## Next\nkeep\n')
        source = '## Scope\n```\n# Fake boundary\n```\nold\n## Next\nkeep\n'
        self.assertEqual(replace_markdown_section(source, '## Scope', '## Scope\nnew'),
                         '## Scope\nnew\n\n## Next\nkeep\n')

    def test_section_rejects_missing_duplicate_and_invalid(self):
        cases = [('section_not_found', '# Other\n', '## Scope'),
                 ('ambiguous_section_heading', '## Scope\na\n## Scope\nb\n', '## Scope'),
                 ('invalid_section_heading', '# Design\n', 'Design')]
        for code, source, heading in cases:
            with self.subTest(code=code):
                self.assert_code(code, replace_markdown_section, source, heading, 'new')

    def test_pin_blocks_apply_but_allows_staging(self):
        pin = self.pin()
        original = self.doc.read_bytes()
        proposal = self.proposal(active_pins=[pin])
        self.assertEqual(proposal['gate_decision'], 'in_place_blocked_stage_successor')
        self.assertEqual(proposal['blocking_pins'], [pin])
        self.assert_code('blocked_by_active_pin', self.apply, proposal, active_pins=[pin])
        self.assertEqual(self.doc.read_bytes(), original)
        self.assertFalse(self.journal.exists())

    @unittest.skipUnless(os.name == 'nt', 'Native fenced writes require this platform')
    def test_pin_clear_commits_through_real_journal(self):
        pin = self.pin()
        proposal = self.proposal(active_pins=[pin], bound_code_paths=['logic.py'])
        self.assert_code('blocked_by_active_pin', self.apply, proposal, active_pins=[pin])
        result = self.apply(proposal)
        expected = b'# Design\r\n\r\n## Scope\r\nnew\r\n\r\n## Next\r\nkeep\r\n'
        self.assertEqual(self.doc.read_bytes(), expected)
        self.assertEqual(result['schema'], APPLIED_SCHEMA)
        self.assertEqual(result['applied_sha256'], hashlib.sha256(expected).hexdigest())
        intents = json.loads((self.journal / 'intents.json').read_text(encoding='utf-8'))
        intent = intents[result['wal_intent_id']]
        self.assertEqual(intent['status'], 'committed')
        self.assertEqual(intent['epoch'], result['wal_epoch'])
        self.assertEqual(intent['target_sha256'], result['applied_sha256'])
        body = {key: value for key, value in result.items() if key != 'applied_digest'}
        encoded = json.dumps(body, sort_keys=True, separators=(',', ':'), ensure_ascii=False)
        self.assertEqual(result['applied_digest'], hashlib.sha256(encoded.encode()).hexdigest())

    def test_quorum_requires_independent_distinct_families(self):
        proposal = self.proposal()
        reviews, supervisors = self.receipts(proposal)
        variants = [(reviews[:1], supervisors), (reviews, supervisors[:0]),
                    ([dict(reviews[0], origin_family=' FAMILY-ALPHA ')] + reviews[1:], supervisors),
                    (reviews, [dict(supervisors[0], origin_family='family-beta'), supervisors[1]]),
                    (reviews, [dict(supervisors[0], origin_family='family-alpha'), supervisors[1]]),
                    ([reviews[0], reviews[0]], supervisors)]
        for review_group, supervisor_group in variants:
            with self.subTest(reviews=review_group, supervisors=supervisor_group):
                self.assert_code('quorum_not_satisfied', verify_doc_amendment_quorum,
                                 proposal, review_receipts=review_group,
                                 supervision_receipts=supervisor_group)
        quorum = verify_doc_amendment_quorum(proposal, review_receipts=reviews,
                                             supervision_receipts=supervisors)
        self.assertEqual(quorum['author_family'], 'family-alpha')
        self.assertEqual(len(quorum['reviewer_families']), 3)

    def test_receipts_fail_closed(self):
        proposal = self.proposal()
        for changes in ({'verdict': 'FAIL'}, {'proposal_digest': 'wrong'},
                        {'blocking_findings': ['unresolved']}, {'origin_family': 'unknown'}):
            reviews, supervisors = self.receipts(proposal)
            reviews[0].update(changes)
            self.assert_code('quorum_not_satisfied', verify_doc_amendment_quorum,
                             proposal, review_receipts=reviews, supervision_receipts=supervisors)
        for changes in ({'decision': 'REJECT'}, {'proposal_digest': 'wrong'},
                        {'blocking_findings': ['unresolved']}, {'origin_family': ''}):
            reviews, supervisors = self.receipts(proposal)
            supervisors[0].update(changes)
            self.assert_code('quorum_not_satisfied', verify_doc_amendment_quorum,
                             proposal, review_receipts=reviews, supervision_receipts=supervisors)
        reviews, supervisors = self.receipts(proposal)
        del reviews[0]['capability_tier']
        self.assert_code('quorum_not_satisfied', verify_doc_amendment_quorum, proposal,
                         review_receipts=reviews, supervision_receipts=supervisors)
        reviews, supervisors = self.receipts(proposal)
        reviews[0]['tier'] = 'tier_s2'
        self.assert_code('quorum_not_satisfied', verify_doc_amendment_quorum, proposal,
                         review_receipts=reviews, supervision_receipts=supervisors)

    def test_base_and_bound_code_drift_prevent_writes(self):
        proposal = self.proposal(bound_code_paths=['logic.py'])
        original = self.doc.read_bytes()
        self.doc.write_bytes(original + b'concurrent edit\r\n')
        self.assert_code('base_doc_drift_detected', self.apply, proposal)
        self.doc.write_bytes(original)
        self.code.write_bytes(b'value = 2\n')
        self.assert_code('bound_code_drift_detected', self.apply, proposal)
        self.assertEqual(self.doc.read_bytes(), original)
        self.assertFalse(self.journal.exists())

    def test_root_relative_pin_reader_checks_unrelated_drift(self):
        pin = dict(pin_owner_id='task-b', path='logic.py', exit_condition='accepted',
                   sha256=hashlib.sha256(self.code.read_bytes()).hexdigest())
        proposal = self.proposal(active_pins=[pin])
        self.code.write_bytes(b'value = 3\n')
        self.assert_code('active_pin_drift_detected', self.apply, proposal, active_pins=[pin])
        self.assert_code('active_pin_drift_detected', self.proposal, active_pins=[pin])

    def test_full_content_required_headings_and_payload_validation(self):
        proposal = self.proposal(new_content='# Design\n## New Scope', section_heading=None,
                                 section_replacement=None, required_headings=['new-scope'])
        self.assertEqual(proposal['target_content_lf'], '# Design\n## New Scope\n')
        self.assert_code('missing_required_heading', self.proposal, required_headings=['absent'])
        self.assert_code('invalid_amendment_payload', self.proposal, new_content='conflict')
        self.assert_code('invalid_author_family', self.proposal, author_family='unknown')
        self.assert_code('invalid_file_ref', self.proposal, rel_path='../outside.md')
        self.assert_code('missing_bound_code_path', self.proposal, bound_code_paths=['absent.py'])

    def test_tampered_proposal_is_rejected_before_disk_access(self):
        proposal = self.proposal()
        proposal['rationale'] = 'changed after review'
        with patch('synodx.interfaces.governance.governed_doc_lifecycle.FencedEpochCoordinator') as coordinator:
            self.assert_code('invalid_amendment_proposal', self.apply, proposal)
            coordinator.assert_not_called()

    def _extra_receipts(self, proposal, reviews, supervisors):
        digest = proposal['proposal_digest']
        extra_reviews = [dict(proposal_digest=digest, verdict='PASS',
                              origin_family='family-eta', capability_tier='tier_s1')]
        extra_supervisors = [dict(proposal_digest=digest, decision='SUPPORT',
                                  origin_family='family-theta', capability_tier='tier_s1')]
        return reviews + extra_reviews, supervisors + extra_supervisors

    def test_legacy_quorum_ignores_project_override(self):
        # A project layer raises the bar, but a legacy call without config_view
        # must keep the default 2 reviewers + 1 supervisors (private sentinel).
        _config_view(self.root, reviewers=4, supervisors=3)
        proposal = self.proposal()
        reviews, supervisors = self.receipts(proposal)
        quorum = verify_doc_amendment_quorum(
            proposal, review_receipts=reviews[:2],
            supervision_receipts=supervisors[:1])
        self.assertEqual(len(quorum['reviewer_families']), 2)
        self.assertEqual(len(quorum['supervisor_families']), 1)

    def test_config_view_enables_two_plus_one_quorum(self):
        view = _config_view(self.root, reviewers=2, supervisors=1)
        self.assertEqual(view['effective']['quorum_min_reviewers'], 2)
        self.assertEqual(view['effective']['quorum_min_supervisors'], 1)
        proposal = self.proposal()
        reviews, supervisors = self.receipts(proposal)
        quorum = verify_doc_amendment_quorum(
            proposal, review_receipts=reviews[:2],
            supervision_receipts=supervisors[:1], config_view=view)
        self.assertEqual(quorum['author_family'], 'family-alpha')
        self.assertEqual(quorum['reviewer_families'], ['family-beta', 'family-gamma'])
        self.assertEqual(quorum['supervisor_families'], ['family-epsilon'])

    def test_config_view_shortfall_self_review_and_overlap_fail(self):
        view = _config_view(self.root, reviewers=2, supervisors=1)
        proposal = self.proposal()
        reviews, supervisors = self.receipts(proposal)
        author = proposal['author_family']
        cases = [
            dict(review_receipts=reviews[:1], supervision_receipts=supervisors[:1]),
            dict(review_receipts=[dict(reviews[0], origin_family=author), reviews[1]],
                 supervision_receipts=supervisors[:1]),
            dict(review_receipts=reviews[:2],
                 supervision_receipts=[dict(supervisors[0],
                                            origin_family=reviews[0]['origin_family'])]),
        ]
        for kwargs in cases:
            with self.subTest(case=kwargs):
                self.assert_code('quorum_not_satisfied', verify_doc_amendment_quorum,
                                 proposal, config_view=view, **kwargs)

    def test_forged_root_and_digest_are_rejected(self):
        view = _config_view(self.root, reviewers=2, supervisors=1)
        proposal = self.proposal()
        reviews, supervisors = self.receipts(proposal)
        tampered_effective = dict(view['effective'], quorum_min_reviewers=1)
        forged_views = [
            dict(view, project_root=''),
            dict(view, project_root=str(self.root / 'somewhere-else')),
            dict(view, effective_digest='0' * 64),
            dict(view, effective=tampered_effective),
        ]
        # Fail-closed is the contract: any DocGovernanceError is acceptable.
        for forged in forged_views:
            with self.subTest(forged=forged):
                with self.assertRaises(DocGovernanceError):
                    verify_doc_amendment_quorum(
                        proposal, review_receipts=reviews[:2],
                        supervision_receipts=supervisors[:1], config_view=forged)

    def test_downgraded_effective_with_recomputed_digest_still_rejected(self):
        # 把 effective 席位降为 1+1，并用正确 _canonical_digest 重算摘要，
        # 使视图内部摘要完全自洽；磁盘上的权威配置仍是 2+1。
        # 校验必须对照权威配置，不能只验证摘要自洽，否则降席可绕过门槛。
        view = _config_view(self.root, reviewers=2, supervisors=1)
        proposal = self.proposal()
        reviews, supervisors = self.receipts(proposal)
        downgraded_effective = dict(
            view['effective'], quorum_min_reviewers=1, quorum_min_supervisors=1)
        forged = dict(view, effective=downgraded_effective,
                      effective_digest=_canonical_digest(downgraded_effective))
        # 摘要确实按被降席后的 effective 正确重算，排除“摘要不匹配”这一拒绝原因。
        self.assertEqual(forged['effective_digest'],
                         _canonical_digest(forged['effective']))
        self.assertNotEqual(forged['effective_digest'], view['effective_digest'])
        # 2 名评审 + 1 名监督满足被降席后的 1+1，若视图被采信本应返回 quorum。
        with self.assertRaises(DocGovernanceError):
            verify_doc_amendment_quorum(
                proposal, review_receipts=reviews[:2],
                supervision_receipts=supervisors[:1], config_view=forged)

    def test_self_reported_seat_downgrade_in_receipt_is_ignored(self):
        view = _config_view(self.root, reviewers=2, supervisors=1)
        proposal = self.proposal()
        reviews, supervisors = self.receipts(proposal)
        downgraded = dict(reviews[0], quorum_min_reviewers=1,
                          quorum_min_supervisors=1, declared_seats=1)
        self.assert_code('quorum_not_satisfied', verify_doc_amendment_quorum,
                         proposal, review_receipts=[downgraded],
                         supervision_receipts=supervisors[:1], config_view=view)

    def test_global_only_override_uses_global_quorum_and_canonical_digest(self):
        from synodx.interfaces.governance.governed_doc_lifecycle import get_effective_audit_quorum
        from synodx.policy.config.layered_config_manager import LayeredConfigError
        global_path = self.root / 'isolated-global.json'
        project_path = self.root / 'coordination' / 'project-config.json'
        # 项目独占法定人数字段写入 global 层必须 fail-closed 拒绝。
        with self.assertRaises(LayeredConfigError) as caught:
            _config_view(self.root, global_reviewers=4, global_supervisors=3)
        self.assertEqual(caught.exception.code, 'project_only_field_in_global_config')
        self.assertFalse(project_path.exists())
        # 清除非法 global 层，改为向 project 层写入 4+3（隔离文件，不读用户全局配置）。
        global_path.unlink()
        view = _config_view(self.root, reviewers=4, supervisors=3)
        self.assertFalse(global_path.exists())
        self.assertEqual(view['effective']['quorum_min_reviewers'], 4)
        self.assertEqual(view['effective']['quorum_min_supervisors'], 3)
        self.assertEqual(view['provenance']['quorum_min_reviewers'], 'project')
        self.assertEqual(view['provenance']['quorum_min_supervisors'], 'project')
        self.assertEqual(view['effective_digest'], _canonical_digest(view['effective']))
        proposal = self.proposal()
        reviews, supervisors = self.receipts(proposal)
        reviews, supervisors = self._extra_receipts(proposal, reviews, supervisors)
        # 4+3 成功、3+2 拒绝。
        quorum = verify_doc_amendment_quorum(
            proposal, review_receipts=reviews, supervision_receipts=supervisors,
            config_view=view)
        self.assertEqual(len(quorum['reviewer_families']), 4)
        self.assertEqual(len(quorum['supervisor_families']), 3)
        self.assert_code('quorum_not_satisfied', verify_doc_amendment_quorum,
                         proposal, review_receipts=reviews[:3],
                         supervision_receipts=supervisors[:2], config_view=view)
        # 权威加载器视图与 project 层视图的规范化法定人数及 canonical policy digest 一致。
        live_view = get_effective_audit_quorum(self.root, global_config_path=global_path)
        self.assertEqual(view['effective'], live_view['effective'])
        self.assertEqual(compute_effective_governance_policy_digest(view['effective']),
                         compute_effective_governance_policy_digest(live_view['effective']))

    def test_get_effective_audit_quorum_export_returns_full_view(self):
        from synodx.interfaces.governance.governed_doc_lifecycle import get_effective_audit_quorum
        _config_view(self.root, reviewers=2, supervisors=1)
        view = get_effective_audit_quorum(self.root)
        for key in ('effective', 'project_root', 'provenance', 'effective_digest'):
            self.assertIn(key, view)
        self.assertEqual(view['effective']['quorum_min_reviewers'], 2)
        self.assertEqual(view['effective']['quorum_min_supervisors'], 1)
        self.assertEqual(view['effective_digest'], _canonical_digest(view['effective']))

    def test_apply_accepts_config_view_with_two_plus_one_quorum(self):
        view = _config_view(self.root, reviewers=2, supervisors=1)
        proposal = self.proposal()
        reviews, supervisors = self.receipts(proposal)
        committed = {'sha256': hashlib.sha256(b'committed').hexdigest(),
                     'intent_id': 'intent-config-view', 'epoch': 1}
        with patch('synodx.interfaces.governance.governed_doc_lifecycle.FencedEpochCoordinator') as coord:
            coord.return_value.reserve_next_inactive_epoch.return_value = 1
            coord.return_value.write_file.return_value = committed
            result = apply_doc_amendment(
                root=self.root, journal_dir=self.journal, proposal=proposal,
                review_receipts=reviews[:2], supervision_receipts=supervisors[:1],
                config_view=view)
        self.assertEqual(result['schema'], APPLIED_SCHEMA)
        self.assertEqual(len(result['quorum']['reviewer_families']), 2)
        self.assertEqual(len(result['quorum']['supervisor_families']), 1)
        self.assertEqual(result['applied_sha256'], committed['sha256'])

    def test_apply_rejects_non_authoritative_config_view_source(self):
        # 权威项目层为 3+2；另建同根非权威 2+1 配置，用 load_effective_config
        # 构造一个摘要真实、内部自洽，但来源不是权威项目路径的视图。
        authoritative = _config_view(self.root, reviewers=3, supervisors=2)
        self.assertEqual(authoritative['effective']['quorum_min_reviewers'], 3)
        self.assertEqual(authoritative['effective']['quorum_min_supervisors'], 2)

        other = self.root / 'unrelated.json'
        _write_layer(other, PROJECT_COOP_CONFIG_SCHEMA,
                     {'quorum_min_reviewers': 2, 'quorum_min_supervisors': 1})
        forged_view = load_effective_config(self.root, project_config_path=other)
        self.assertEqual(forged_view['project_root'], str(self.root.resolve()))
        self.assertEqual(forged_view['effective_digest'],
                         _canonical_digest(forged_view['effective']))
        self.assertEqual(forged_view['effective']['quorum_min_reviewers'], 2)
        self.assertEqual(forged_view['effective']['quorum_min_supervisors'], 1)

        proposal = self.proposal()
        reviews, supervisors = self.receipts(proposal)
        original = self.doc.read_bytes()

        # 反例：仅 2+1 票 + 非权威来源视图必须 fail-closed，且原文件不变。
        with self.assertRaises(DocGovernanceError):
            self.apply(proposal, review_receipts=reviews[:2],
                       supervision_receipts=supervisors[:1], config_view=forged_view)
        self.assertEqual(self.doc.read_bytes(), original)
        self.assertFalse(self.journal.exists())

        # 正对照：权威 3+2 真实配置 + 完整票成功，证明拒绝不是无关输入错误造成。
        result = self.apply(proposal, config_view=authoritative)
        self.assertEqual(result['schema'], APPLIED_SCHEMA)
        self.assertEqual(len(result['quorum']['reviewer_families']), 3)
        self.assertEqual(len(result['quorum']['supervisor_families']), 2)

    def test_verify_quorum_rejects_non_authoritative_config_view_source(self):
        # 与 apply 入口同源：权威项目层 3+2，同根非权威 2+1 配置产出摘要真实、
        # 内部自洽的视图；独立验票入口同样不得据此降席。
        authoritative = _config_view(self.root, reviewers=3, supervisors=2)
        self.assertEqual(authoritative['effective']['quorum_min_reviewers'], 3)
        self.assertEqual(authoritative['effective']['quorum_min_supervisors'], 2)

        other = self.root / 'unrelated.json'
        _write_layer(other, PROJECT_COOP_CONFIG_SCHEMA,
                     {'quorum_min_reviewers': 2, 'quorum_min_supervisors': 1})
        forged_view = load_effective_config(
            self.root, global_config_path=self.root / 'isolated-global.json',
            project_config_path=other)
        self.assertEqual(forged_view['project_root'], str(self.root.resolve()))
        self.assertEqual(forged_view['effective_digest'],
                         _canonical_digest(forged_view['effective']))
        self.assertEqual(forged_view['effective']['quorum_min_reviewers'], 2)
        self.assertEqual(forged_view['effective']['quorum_min_supervisors'], 1)

        proposal = self.proposal()
        reviews, supervisors = self.receipts(proposal)
        # 反例：仅 2+1 票 + 非权威来源视图必须 fail-closed。
        with self.assertRaises(DocGovernanceError):
            verify_doc_amendment_quorum(
                proposal, review_receipts=reviews[:2],
                supervision_receipts=supervisors[:1], config_view=forged_view)

        # 正对照：合法权威 2+1 配置 + 同样 2+1 票应通过，
        # 证明上面的拒绝不是票数不足或无关输入错误所致。
        control_root = self.root / 'control'
        legal_view = _config_view(control_root, reviewers=2, supervisors=1)
        quorum = verify_doc_amendment_quorum(
            proposal, review_receipts=reviews[:2],
            supervision_receipts=supervisors[:1], config_view=legal_view)
        self.assertEqual(quorum['author_family'], 'family-alpha')
        self.assertEqual(quorum['reviewer_families'], ['family-beta', 'family-gamma'])
        self.assertEqual(quorum['supervisor_families'], ['family-epsilon'])

        # 显式 config_view 缺 project_path 或为空也拒绝：无法证明来源权威时 fail-closed，
        # 即便其余字段（含摘要）完全有效。
        missing_path = {key: value for key, value in legal_view.items()
                        if key != 'project_path'}
        empty_path = dict(legal_view, project_path='')
        for bad in (missing_path, empty_path):
            with self.subTest(bad=bad):
                with self.assertRaises(DocGovernanceError):
                    verify_doc_amendment_quorum(
                        proposal, review_receipts=reviews[:2],
                        supervision_receipts=supervisors[:1], config_view=bad)

    def test_rootless_config_view_binds_canonical_default_digest_and_forgeries(self):
        # 两层都未覆盖：全局层与项目层均不存在，effective 必须来自默认分层配置，
        # 且 effective_digest 必须绑定该 effective 的 canonical 摘要（不只看默认人数）。
        view = _config_view(self.root)
        self.assertIs(view['global_exists'], False)
        self.assertIs(view['project_exists'], False)
        self.assertEqual(view['effective']['quorum_min_reviewers'], 2)
        self.assertEqual(view['effective']['quorum_min_supervisors'], 1)
        self.assertEqual(view['provenance']['quorum_min_reviewers'], 'default')
        self.assertEqual(view['provenance']['quorum_min_supervisors'], 'default')
        self.assertRegex(view['effective_digest'], r'^[0-9a-f]{64}$')
        self.assertEqual(view['effective_digest'], _canonical_digest(view['effective']))

        proposal = self.proposal()
        reviews, supervisors = self.receipts(proposal)
        # 正对照：合法视图本身可用，证明后续拒绝不是无关输入错误造成。
        quorum = verify_doc_amendment_quorum(
            proposal, review_receipts=reviews, supervision_receipts=supervisors,
            config_view=view)
        self.assertEqual(quorum['author_family'], 'family-alpha')
        self.assertEqual(len(quorum['reviewer_families']), 3)
        self.assertEqual(len(quorum['supervisor_families']), 2)
        # 故意篡改摘要与传入 None 摘要都必须 fail-closed。
        forged = [dict(view, effective_digest='0' * 64),
                  dict(view, effective_digest=None)]
        for config_view in forged:
            with self.subTest(config_view=config_view):
                with self.assertRaises(DocGovernanceError):
                    verify_doc_amendment_quorum(
                        proposal, review_receipts=reviews,
                        supervision_receipts=supervisors, config_view=config_view)

    def test_rootless_history_quorum_call_digest_matches_live_layered_default(self):
        from synodx.interfaces.governance.governed_doc_lifecycle import get_effective_audit_quorum
        import synodx.policy.config.layered_config_manager as layered

        # 带根历史调用：保留原有断言，确认 get_effective_audit_quorum(root) 与
        # load_effective_config(root) 同源，且 effective_digest 绑定 effective 的 canonical 摘要。
        view = get_effective_audit_quorum(self.root)
        baseline = load_effective_config(self.root)
        self.assertRegex(view['effective_digest'], r'^[0-9a-f]{64}$')
        self.assertEqual(view['effective_digest'], _canonical_digest(view['effective']))
        self.assertEqual(view['project_root'], str(self.root.resolve()))
        self.assertEqual(view['effective'], baseline['effective'])
        self.assertEqual(view['effective_digest'], baseline['effective_digest'])
        self.assertEqual(view['effective_digest'], _canonical_digest(baseline['effective']))

        # 历史无根纯调用：完全省略 config_view，调用点也不传 root。
        # 用 wraps 透明记录真实默认生成器 _defaults 实际返回的 dict（不伪造、不替换），
        # 断言返回的 effective_digest 绑定该 dict 的 canonical 摘要，而非只比较人数。
        proposal = self.proposal()
        reviews, supervisors = self.receipts(proposal)
        real_defaults = layered._defaults
        recorded = {}

        def recording_defaults(project_root):
            produced = real_defaults(project_root)
            recorded['effective'] = produced
            return produced

        with patch.object(layered, '_defaults', wraps=real_defaults,
                          side_effect=recording_defaults):
            quorum = verify_doc_amendment_quorum(
                proposal, review_receipts=reviews, supervision_receipts=supervisors)
        self.assertIn('effective', recorded, '无根调用必须触发真实默认生成器 _defaults')
        self.assertRegex(quorum['effective_digest'], r'^[0-9a-f]{64}$')
        self.assertEqual(quorum['effective_digest'],
                         _canonical_digest(recorded['effective']))

        # 显式 config_view=None 必须被拒绝（不得静默回退到默认），与省略参数区分语义。
        with self.assertRaises(DocGovernanceError):
            verify_doc_amendment_quorum(
                proposal, review_receipts=reviews,
                supervision_receipts=supervisors, config_view=None)


if __name__ == '__main__':
    unittest.main()
