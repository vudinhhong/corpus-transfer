"""Compare an expected corpus with an observed one.

The comparison is independent of IDs and of annotation order:

* documents are matched by document id, then by the run's id table, then by
  text hash when that is unique;
* documents are only compared when their texts are identical;
* spans are compared as multisets of ``(label, segments)``;
* relations are compared as multisets of ``(label, source span, target span)``
  where span identity comes from the span matching (so identical duplicate
  spans are interchangeable, and a span whose label changed does not hide its
  relations);
* unmatched items are diagnosed only when the pairing is unique; otherwise they
  are reported as missing/unexpected.
"""

from __future__ import annotations

from .engine import AnnotationOutcome, DocumentOutcome, VerifyResult, verify

__all__ = ["AnnotationOutcome", "DocumentOutcome", "VerifyResult", "verify"]
