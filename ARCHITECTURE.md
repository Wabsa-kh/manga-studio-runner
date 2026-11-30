# VNext implementation direction

The existing production runs own a single Drive checkpoint. The Colab handoff restores it, then publishes an immutable manifest and moves the latest pointer. That is why concurrency is gated across GitHub workflows today. Turning off that gate would risk lost updates. Existing modules for ingestion, extraction, writing, speech, upscaling, rendering, and publishing remain the source of the stage implementations.

VNext owns a transactional task database. SQLite is sufficient for the first localhost control plane, where the application is the sole database host. Remote workers will use a control API. A hosted shared deployment can move the same task and lease rules to PostgreSQL. Drive remotes hold media under verified hashes. Operational state does not depend on a mutable Drive folder date.

A resource can be checked independently without activating production. Today the resource checks run in parallel for different profiles. A lease token fences completion from an expired worker. Resource probes are safe to retry because they do not write media or request inference.

## First production canary

1. Import the catalog and current manifest into VNext in read-only mode. Verify hashes and provenance and retain the existing checkpoint.
2. Register one book with explicit chapter ranges. Give each chapter a unique task key. Two authorized workers claim disjoint ranges and return verified chapter receipts. Reassemble inventory by source order.
3. Claim a page-reading batch as soon as a chapter receipt is available. Reserve request and token capacity before dispatch. Keep writing and rendering dependencies explicit so a failed task blocks only its downstream work.
4. Test with the saved video assets and a separate output prefix before switching production. Measure transfer, execution, and wait time separately. Keep schedules and publication disabled during the canary.

The current archive audit found a nearly full Drive and independent writer, renderer, and runtime failures. Multi-remote placement, reserve thresholds, and reference-based cleanup require validation before migration. Existing assets and schedules remain under the old pipeline's control.
