#!/usr/bin/env python3
"""Stdlib tests using synthetic fixtures, NOT target-model behavioral evaluations."""
import copy
import hashlib
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent

def load(name):
    spec = importlib.util.spec_from_file_location(name, HERE / (name + '.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module

vs = load('validate_skill')
ve = load('validate_environment')
VALID = '---\nname: sample-skill\ndescription: Use when testing sample workflows.\n---\n# Sample\nDo bounded work.\n'


class SkillTests(unittest.TestCase):
    def check(self, text=VALID, **kw):
        with tempfile.TemporaryDirectory() as t:
            p = Path(t) / 'sample-skill'
            p.mkdir()
            (p / 'SKILL.md').write_text(text)
            return vs.validate(p, **kw)

    def test_minimal(self):
        self.assertTrue(self.check()['ok'])
    def test_duplicate(self):
        with self.assertRaises(ValueError):
            self.check(VALID.replace('description:', 'name: another\ndescription:'))
    def test_long_description(self):
        self.assertFalse(self.check(VALID.replace('Use when testing sample workflows.', 'a'*1025))['ok'])
    def test_bad_name(self):
        for name in ['Sample-skill','-sample','sample--skill','sample_thing','a'*65]:
            self.assertFalse(self.check(VALID.replace('sample-skill',name))['ok'])
    def test_directory_mismatch(self):
        self.assertFalse(self.check(VALID.replace('sample-skill','other-name'))['ok'])
    def test_unknown_field(self):
        self.assertFalse(self.check(VALID.replace('description:', 'priority: high\ndescription:'))['ok'])
    def test_compatibility_limit(self):
        self.assertFalse(self.check(VALID.replace('description:', 'compatibility: '+ 'x'*501+'\ndescription:'))['ok'])
    def test_empty_description(self):
        self.assertFalse(self.check(VALID.replace('Use when testing sample workflows.', '""'))['ok'])
    def test_duplicate_metadata(self):
        with self.assertRaises(ValueError):
            self.check(VALID.replace('description:', 'metadata:\n  key: a\n  key: b\ndescription:'))
    def test_deep_reference(self):
        with tempfile.TemporaryDirectory() as t:
            p=Path(t)/'sample-skill';p.mkdir();(p/'references/nested').mkdir(parents=True)
            (p/'references/nested/a.md').write_text('a')
            (p/'SKILL.md').write_text(VALID+'[deep](references/nested/a.md)')
            self.assertFalse(vs.validate(p)['ok'])
    def test_external_link_not_fetched(self):
        self.assertTrue(self.check(VALID+'[source](https://example.org/guide)')['ok'])
    def test_metadata_strings(self):
        self.assertTrue(self.check(VALID.replace('description:', 'metadata:\n  version: "1.0"\ndescription:'))['ok'])
    def test_metadata_number(self):
        with self.assertRaises(ValueError):
            self.check(VALID.replace('description:', 'metadata:\n  version: 1.0\ndescription:'))
    def test_yaml_anchor_rejected(self):
        with self.assertRaises(ValueError):
            self.check(VALID.replace('Use when testing sample workflows.', '&alias value'))
    def test_folded(self):
        self.assertTrue(self.check(VALID.replace('description: Use when testing sample workflows.', 'description: >-\n  Use when testing\n  sample workflows.'))['ok'])
    def test_single_quotes(self):
        self.assertTrue(self.check(VALID.replace('Use when testing sample workflows.', "'Use when it''s needed.'"))['ok'])
    def test_broken_link(self):
        self.assertFalse(self.check(VALID+'[missing](references/nope.md)\n')['ok'])
    def test_inline_resource(self):
        self.assertFalse(self.check(VALID+'Read `references/nope.md`.\n')['ok'])
    def test_path_escape(self):
        self.assertFalse(self.check(VALID+'[escape](../outside.md)\n')['ok'])
    def test_encoded_escape(self):
        self.assertFalse(self.check(VALID+'[escape](%2e%2e/outside.md)\n')['ok'])
    def test_unsafe_scheme(self):
        self.assertFalse(self.check(VALID+'[x](javascript:alert)\n')['ok'])
    def test_line_cap(self):
        self.assertFalse(self.check(VALID+'x\n'*500)['ok'])
    def test_token_warning(self):
        result=self.check(VALID+'x'*21000)
        self.assertTrue(result['warnings'])
        self.assertFalse(self.check(VALID+'x'*21000, strict=True)['ok'])
    def test_exact_requires_attestation(self):
        self.assertFalse(self.check(require_exact=True)['ok'])
    def test_exact_attestation(self):
        counts={'skill_sha256':hashlib.sha256(VALID.encode()).hexdigest(),'tokenizer':'fixture-tokenizer','body_tokens':8}
        self.assertTrue(self.check(counts=counts,require_exact=True)['ok'])
        counts['skill_sha256']='wrong'
        self.assertFalse(self.check(counts=counts)['ok'])
    def test_antipattern_hint(self):
        self.assertFalse(self.check(VALID+'Iterate forever\n',strict=True)['ok'])
    def test_missing_frontmatter(self):
        with self.assertRaises(ValueError): self.check('# Missing')
    def test_empty_body(self):
        self.assertFalse(self.check(VALID.split('# Sample')[0])['ok'])
    def test_link_and_resource(self):
        with tempfile.TemporaryDirectory() as t:
            p=Path(t)/'sample-skill';p.mkdir();(p/'references').mkdir()
            (p/'references/info.md').write_text('# Info')
            (p/'SKILL.md').write_text(VALID+'[info](references/info.md)')
            self.assertTrue(vs.validate(p,strict=True)['ok'])
            (p/'SKILL.md').write_text(VALID)
            self.assertFalse(vs.validate(p,strict=True)['ok'])
    def test_symlink_escape(self):
        with tempfile.TemporaryDirectory() as t:
            p=Path(t)/'sample-skill';p.mkdir();(p/'references').mkdir()
            outside=Path(t)/'outside.md';outside.write_text('outside')
            try: (p/'references/link.md').symlink_to(outside)
            except (OSError,NotImplementedError): self.skipTest('symlinks unavailable')
            (p/'SKILL.md').write_text(VALID+'[x](references/link.md)')
            self.assertFalse(vs.validate(p)['ok'])


class EnvironmentTests(unittest.TestCase):
    def fixture(self):
        result={'schema_version':'1.0','checked_at':'2026-11-24','blockers':[],'human_review_required':False}
        for k in ve.REQUIRED:
            result[k]={'status':'observed','summary':'Synthetic test fixture only','evidence':['fixture:'+k],'blocking':False}
        return result
    def test_complete(self):
        self.assertEqual(ve.validate(self.fixture()),[])
    def test_missing_model(self):
        d=self.fixture();del d['model'];self.assertTrue(ve.validate(d))
    def test_unknown_core(self):
        d=self.fixture();d['model'].update(status='unknown',reason='not supplied');self.assertTrue(ve.validate(d))
    def test_blocking(self):
        d=self.fixture();d['tools']['blocking']=True;self.assertTrue(ve.validate(d))
    def test_unreviewed(self):
        d=self.fixture();d['human_review_required']=True;self.assertTrue(ve.validate(d))
    def test_empty_evidence(self):
        d=self.fixture();d['harness']['evidence']=[];self.assertTrue(ve.validate(d))
    def test_nonblocking_unavailable(self):
        d=self.fixture();d['evaluation'].update(status='unavailable',reason='No target runtime; delivery remains unevaluated',evidence=[])
        self.assertEqual(ve.validate(d),[])
    def test_template_is_blocked(self):
        d=json.loads((HERE.parent/'assets/environment-manifest.json').read_text())
        self.assertTrue(ve.validate(d))


if __name__ == '__main__':
    unittest.main(verbosity=2)
