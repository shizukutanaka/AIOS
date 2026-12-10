"""Regression tests: DGDRSpec.max_gpus had a range owner on only one path (P-13).

``max_gpus`` is a count of physical devices, so only a positive integer
is meaningful. The invariant could not move into
``DGDRSpec.__post_init__``: ``test_category_audit_fixes_57`` pins that a
spec with ``max_gpus <= 0`` can be *constructed* and that
``estimate_dgdr_resources`` is the consumer that raises. So the check
lived only inside estimate, as a bare ``<= 0`` comparison — and the
other consumer, ``generate_dgdr_yaml``, never called estimate:

- 0 / negative counts were written into the manifest's
  ``constraints.maxGPUs`` verbatim, producing a deployment manifest
  whose GPU cap is meaningless.
- NaN / ±infinity — invisible to a ``<= 0`` comparison — became bare
  ``NaN`` / ``Infinity`` literals when the manifest was serialised,
  i.e. invalid JSON out of ``deploy manifest``'s code path.
- Fractional (2.5), string ("4"), None, and bool values were likewise
  written as-is.

Estimate had the mirror gap: NaN / infinity passed its ``<= 0`` check
and were silently treated as "no cap", and non-numeric values crashed
with a bare TypeError instead of a reasoned rejection.

Both consumers now share ``_validate_max_gpus`` (positive integer,
bool excluded — the same int contract as the config layer). The
construction-side behaviour the existing tests pin is unchanged: a
spec with a bad ``max_gpus`` can still be constructed; the consumers
raise.
"""

from __future__ import annotations

import json
import math
import unittest

from aictl.runtime.dynamo import (
    DGDRSpec,
    estimate_dgdr_resources,
    generate_dgdr_yaml,
)

MODEL = "meta-llama/Llama-3.2-8B-Instruct"

BAD_COUNTS = [0, -1, -100, 2.5, "4", None, True, False,
              float("nan"), float("inf"), float("-inf")]


class TestManifestMaxGpusGuard(unittest.TestCase):
    """generate_dgdr_yaml must reject a non-positive-integer max_gpus."""

    def test_bad_counts_raise_with_reason(self):
        for bad in BAD_COUNTS:
            with self.subTest(max_gpus=bad):
                spec = DGDRSpec(model=MODEL, max_gpus=bad)
                with self.assertRaises(ValueError) as ctx:
                    generate_dgdr_yaml(spec)
                self.assertIn("max_gpus", str(ctx.exception))

    def test_valid_counts_written_verbatim(self):
        for good in (1, 4, 8):
            with self.subTest(max_gpus=good):
                manifest = generate_dgdr_yaml(DGDRSpec(model=MODEL, max_gpus=good))
                self.assertEqual(manifest["spec"]["constraints"]["maxGPUs"], good)

    def test_default_manifest_is_strict_json(self):
        # The manifest is printed via json.dumps on the CLI path; the
        # default spec must serialise as strict JSON (no NaN/Infinity).
        manifest = generate_dgdr_yaml(DGDRSpec(model=MODEL))
        text = json.dumps(manifest)
        parsed = json.loads(
            text,
            parse_constant=lambda c: (_ for _ in ()).throw(
                ValueError(f"non-strict constant {c}")),
        )
        self.assertEqual(parsed["spec"]["constraints"]["maxGPUs"], 8)


class TestEstimateMaxGpusGuard(unittest.TestCase):
    """estimate keeps raising for <= 0 and now reasons about the rest."""

    def test_bad_counts_raise_value_error(self):
        for bad in BAD_COUNTS:
            with self.subTest(max_gpus=bad):
                spec = DGDRSpec(model=MODEL, max_gpus=bad)
                with self.assertRaises(ValueError) as ctx:
                    estimate_dgdr_resources(spec)
                self.assertIn("max_gpus", str(ctx.exception))

    def test_nan_no_longer_silently_uncapped(self):
        # Before the fix, NaN passed the <= 0 check and the estimate
        # quietly behaved as if there were no cap at all.
        spec = DGDRSpec(model=MODEL, max_gpus=float("nan"))
        with self.assertRaises(ValueError):
            estimate_dgdr_resources(spec)

    def test_positive_cap_still_applies(self):
        est = estimate_dgdr_resources(
            DGDRSpec(model="meta-llama/Llama-3.1-70B", hardware="H100",
                     max_gpus=1))
        self.assertEqual(est["gpus_needed"], 1)
        self.assertTrue(math.isfinite(est["gpus_needed"]))


class TestConstructionContractUnchanged(unittest.TestCase):
    """The pinned construction behaviour: the spec itself does not raise."""

    def test_spec_with_bad_max_gpus_can_be_constructed(self):
        for bad in (0, -1):
            with self.subTest(max_gpus=bad):
                spec = DGDRSpec(model=MODEL, max_gpus=bad)
                self.assertEqual(spec.max_gpus, bad)


if __name__ == "__main__":
    unittest.main()
