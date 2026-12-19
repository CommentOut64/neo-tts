from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import asyncio

from backend.app.repositories.edit_session_repository import EditSessionRepository
from backend.app.services.edit_asset_store import AssetGcReport, EditAssetStore
from backend.app.services.edit_session_runtime import EditSessionRuntime
from backend.app.services.project_session_service import ProjectSessionService


@dataclass(frozen=True)
class MaintenanceReport:
    recovered_document_id: str | None = None
    zombie_job_ids: list[str] = field(default_factory=list)
    zombie_export_job_ids: list[str] = field(default_factory=list)
    staging_purged_count: int = 0
    preview_purged_count: int = 0
    orphan_preview_removed_count: int = 0
    formal_gc_report: AssetGcReport = field(
        default_factory=lambda: AssetGcReport(deleted_asset_paths=[], kept_asset_paths=[])
    )


class EditSessionMaintenanceService:
    def __init__(
        self,
        *,
        repository: EditSessionRepository,
        asset_store: EditAssetStore,
        runtime: EditSessionRuntime,
        project_session: ProjectSessionService | None = None,
        interval_seconds: float = 300.0,
    ) -> None:
        self._repository = repository
        self._asset_store = asset_store
        self._runtime = runtime
        self._project_session = project_session
        self._interval_seconds = interval_seconds
        self.last_periodic_report = MaintenanceReport()

    async def reconcile_on_startup(self) -> MaintenanceReport:
        if self._project_session is not None and hasattr(self._project_session, "recover_workspace_on_startup"):
            self._project_session.recover_workspace_on_startup()
        recoverable = self._repository.load_recoverable_state()
        recovered_document_id = recoverable.active_session.document_id if recoverable is not None else None
        zombie_job_ids: list[str] = []
        zombie_export_job_ids: list[str] = []
        active_session = self._repository.get_active_session()
        for job in self._repository.list_non_terminal_jobs():
            checkpoint = self._repository.get_latest_checkpoint(job.document_id)
            if checkpoint is not None and checkpoint.job_id == job.job_id:
                if checkpoint.status == "paused" or job.pause_requested:
                    terminal_status = "paused"
                    self._repository.save_checkpoint(
                        checkpoint.model_copy(
                            update={
                                "status": "resumable",
                                "updated_at": datetime.now(timezone.utc),
                            }
                        )
                    )
                elif checkpoint.status == "cancelled_partial" or job.cancel_requested:
                    terminal_status = "cancelled_partial"
                else:
                    terminal_status = "failed"
            else:
                terminal_status = "cancelled_partial" if job.cancel_requested else "failed"
            self._repository.mark_job_terminal(
                job.job_id,
                status=terminal_status,
                message="Recovered on startup after interrupted render job.",
            )
            zombie_job_ids.append(job.job_id)

        for export_job in self._repository.list_non_terminal_export_jobs():
            if export_job.staging_dir:
                self._asset_store.cleanup_export_staging_dir(export_job.staging_dir)
            self._repository.mark_export_job_terminal(
                export_job.export_job_id,
                status="failed",
                message="Recovered on startup after interrupted export job.",
            )
            zombie_export_job_ids.append(export_job.export_job_id)

        if active_session is not None and zombie_job_ids:
            recovered_status = "ready" if recoverable is not None else "failed"
            self._repository.upsert_active_session(
                active_session.model_copy(
                    update={
                        "active_job_id": None,
                        "session_status": recovered_status,
                        "updated_at": datetime.now(timezone.utc),
                    }
                )
            )

        # 崩溃恢复后收敛残留的 registered / accepted 操作回执
        self._reconcile_pending_operation_receipts()

        cleanup_report = self._run_cleanup_cycle(cleanup_orphan_previews=True)
        report = MaintenanceReport(
            recovered_document_id=recovered_document_id,
            zombie_job_ids=zombie_job_ids,
            zombie_export_job_ids=zombie_export_job_ids,
            staging_purged_count=cleanup_report.staging_purged_count,
            preview_purged_count=cleanup_report.preview_purged_count,
            orphan_preview_removed_count=cleanup_report.orphan_preview_removed_count,
            formal_gc_report=cleanup_report.formal_gc_report,
        )
        self.last_periodic_report = report
        return report

    def _reconcile_pending_operation_receipts(self) -> None:
        """启动恢复时收敛未决操作回执：有终态作业/已提交证据据此恢复，否则记为 not_applied。"""
        now = datetime.now(timezone.utc)
        current_rev = self._repository.get_state_revision()
        for receipt in self._repository.list_pending_operation_receipts():
            if receipt.install_token and self._repository.project_install_committed(receipt.install_token):
                self._repository.upsert_operation_receipt(
                    receipt.model_copy(
                        update={
                            "status": "finished",
                            "outcome": "applied",
                            "committed": True,
                            "result_state_revision": receipt.result_state_revision or current_rev,
                            "updated_at": now,
                        }
                    )
                )
                continue
            if receipt.job_id:
                job = self._repository.get_render_job(receipt.job_id)
                if job is not None and job.status in {"completed", "paused", "cancelled_partial", "failed"}:
                    checkpoint = (
                        self._repository.get_latest_checkpoint(job.document_id)
                        if job.status in {"paused", "cancelled_partial"}
                        else None
                    )
                    committed = job.committed_document_version is not None or job.status in {
                        "completed",
                        "paused",
                        "cancelled_partial",
                    }
                    self._repository.upsert_operation_receipt(
                        receipt.model_copy(
                            update={
                                "status": "finished",
                                "outcome": job.status,
                                "committed": committed,
                                "result_document_id": job.document_id,
                                "result_document_version": job.committed_document_version or job.result_document_version,
                                "result_checkpoint_id": checkpoint.checkpoint_id if checkpoint is not None else None,
                                "result_state_revision": current_rev,
                                "updated_at": now,
                            }
                        )
                    )
                    continue
            # 无提交证据且旧进程已终止，收敛为 not_applied
            self._repository.upsert_operation_receipt(
                receipt.model_copy(
                    update={
                        "status": "finished",
                        "outcome": "not_applied",
                        "committed": False,
                        "result_state_revision": current_rev,
                        "updated_at": now,
                    }
                )
            )

    async def run_periodic_loop(self) -> None:
        while True:
            self.last_periodic_report = self._run_cleanup_cycle(cleanup_orphan_previews=False)
            await asyncio.sleep(self._interval_seconds)

    def _run_cleanup_cycle(self, *, cleanup_orphan_previews: bool) -> MaintenanceReport:
        referenced_graph = self._repository.collect_referenced_asset_ids()
        staging_purged_count = self._asset_store.cleanup_expired_staging()
        preview_purged_count = self._asset_store.purge_expired_preview_assets()
        orphan_preview_removed_count = (
            self._asset_store.cleanup_orphan_preview_assets(referenced_graph.preview_asset_ids)
            if cleanup_orphan_previews
            else 0
        )
        active_session = self._repository.get_active_session()
        if active_session is not None and active_session.active_job_id is not None:
            formal_gc_report = AssetGcReport(deleted_asset_paths=[], kept_asset_paths=[])
        else:
            if self._project_session is None:
                formal_gc_report = self._asset_store.collect_unreferenced_formal_assets(
                    referenced_graph.as_relative_asset_paths()
                )
            else:
                formal_gc_report = self._project_session.collect_unreferenced_formal_assets(
                    referenced_graph.as_relative_asset_paths(),
                    asset_store=self._asset_store,
                )
        return MaintenanceReport(
            recovered_document_id=(
                self._repository.get_active_session().document_id
                if self._repository.get_active_session() is not None
                else None
            ),
            staging_purged_count=staging_purged_count,
            preview_purged_count=preview_purged_count,
            orphan_preview_removed_count=orphan_preview_removed_count,
            formal_gc_report=formal_gc_report,
        )
