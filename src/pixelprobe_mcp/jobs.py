"""有界 FIFO 调度、任务状态持久化与结果领取。"""
from __future__ import annotations

import json
import os
import threading
import time
import uuid
import re
from collections import OrderedDict
from contextlib import contextmanager
from hashlib import sha256
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import anyio
from pydantic import BaseModel

from pixelprobe_mcp.config import FileIdentity, ServerConfig, PathAccessError, _is_reparse_point
from pixelprobe_mcp.maintenance import is_expired, read_job_file
from pixelprobe_mcp.diagnostics import actionable_error, record_diagnostic
from pixelprobe_mcp.models import ToolEnvelope
from pixelprobe.utils.resource_budget import system_available_memory_bytes, system_low_memory_bytes
from pixelprobe_mcp.resource_plan import CONTROL_BYTES, LIGHT_CAPABILITIES, RUNTIME_BYTES
from pixelprobe_mcp.worker import PLAN_EXCEEDS_TOTAL, WorkerError, run_operation_sync


class QueueFullError(RuntimeError):
    pass


class ResourceBudgetExceededError(RuntimeError):
    """单任务声明的资源预算超过全局预算。"""
    pass


class JobNotFoundError(KeyError):
    pass


MIB = 1024 * 1024
# 维护最多扫描 10000 项，成功任务至少两个文件。4096 覆盖同量级工作集，
# 留出图片和租约空间。淘汰仅影响自动引用，不影响结果领取。
MAX_RESULT_MEDIA = 4096


@dataclass(frozen=True, slots=True)
class MediaRef:
    path: str
    identity: FileIdentity | None
    expires: float


def _expired_error() -> WorkerError:
    return WorkerError("MCP_JOB_EXPIRED：任务已超过保留期，请重新提交")


def _storage_error() -> WorkerError:
    return WorkerError("MCP_STORAGE_UNAVAILABLE：无法访问任务存储，请检查权限和磁盘状态")


OPERATION_DEFAULT_RESOURCES: dict[str, tuple[int, int]] = {
    "list_artifacts": (32 * MIB, 0),
    "read_artifact": (64 * MIB, 0),
}
# 媒体任务的最低预留（运行时余量 + 384 MiB 分析内存）。提交时实际预留取它与
# "总预算 ÷ 工作进程数"中较大者，且预留就是执行期硬上限、不随估算收缩；
# 按本机自动预算时份额通常远大于它，它只在总预算被设得很小时起作用
MEDIA_DEFAULT_MEMORY = RUNTIME_BYTES + 384 * MIB
# 写结果包的能力预留临时空间；走引擎的能力把解码帧放在共享帧存储，需要更大的临时空间
CAPABILITY_DEFAULT_TEMPORARY: dict[str, int] = {
    **{name: 512 * MIB for name in (
        "evidence", "first_change", "compare_media", "quality_overview",
    )},
    **{name: 2048 * MIB for name in (
        "generate", "timeline", "xt", "yt", "reduce", "spectrum", "spectrum2d", "flow",
    )},
}


def estimate_operation_resources(
    operation: str, payload: dict[str, Any] | None = None,
) -> tuple[int, int]:
    if operation == "capability" and isinstance(payload, dict):
        default_mem = 64 * MIB
        default_temp = CAPABILITY_DEFAULT_TEMPORARY.get(str(payload.get("capability")), 0)
    else:
        default_mem, default_temp = OPERATION_DEFAULT_RESOURCES.get(operation, (64 * MIB, 0))
    if payload and isinstance(payload, dict):
        if "media_path" in payload or "bundle_path" in payload:
            # 引擎、NumPy、原生库及 Python 本身也消耗内存；实际计划在受限子进程内细化。
            default_mem = max(default_mem, MEDIA_DEFAULT_MEMORY)
            default_temp = max(default_temp, 4 * 1024 * 1024)
        custom_mem = payload.get("required_memory_bytes")
        custom_temp = payload.get("required_temporary_bytes")
        if custom_mem is not None:
            default_mem = max(default_mem, int(custom_mem))
        if custom_temp is not None:
            default_temp = max(default_temp, int(custom_temp))
    return default_mem, default_temp


def is_memory_failure(message: str) -> bool:
    """可以靠加大额度解决的内存失败：超出任务额度、内存分配失败、整机内存过低、引擎单步上限不足。

    估算超出整份总预算的不算：加大到总预算也做不完，重试只会白等。
    """
    return (message.startswith(("MCP_RESOURCE_LIMIT", "MATERIALIZATION_LIMIT_EXCEEDED"))
            and PLAN_EXCEEDS_TOTAL not in message)


def _system_has_room(operation: str, payload: dict[str, Any]) -> bool:
    """整机空闲内存是否够启动该任务：保底余量 + 该类任务的默认预留。

    只读元数据的轻任务和结果包读取不检查，内存紧张时也能查看信息与任务状态。
    """
    if operation != "capability" or payload.get("capability") in LIGHT_CAPABILITIES:
        return True
    need, _ = estimate_operation_resources(operation, payload)
    return system_available_memory_bytes() >= system_low_memory_bytes() + need


_JOB_IMAGE = re.compile(r"[0-9a-f]{32}\.\d{1,3}\.png")


def job_files(root: Path, job_id: str) -> list[Path]:
    """某个任务的全部已知文件：记录、结果与按序号保存的图片（不做宽泛通配删除）。"""
    files = [root / f"{job_id}{suffix}" for suffix in (".json", ".request.json", ".result.json", ".png")]
    files.extend(
        path for path in root.glob(f"{job_id}.*.png")
        if _JOB_IMAGE.fullmatch(path.name) and path.name.startswith(job_id)
    )
    return files


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


@dataclass(slots=True)
class Job:
    job_id: str
    operation: str
    payload: dict[str, Any]
    timeout_seconds: float
    persistent: bool
    status: str = "queued"
    created_at: str = field(default_factory=_now)
    started_at: str | None = None
    finished_at: str | None = None
    error: str | None = None
    error_code: str | None = None
    retryable: bool | None = None
    suggested_action: str | None = None
    diagnostic_id: str | None = None
    result: Any = None
    result_ready: bool = False
    result_sha256: str | None = None
    cancel_event: threading.Event = field(default_factory=threading.Event)
    future: Future | None = None
    queued_at: float = field(default_factory=time.monotonic)
    queue_timer: threading.Timer | None = None
    required_memory_bytes: int = 0
    required_temporary_bytes: int = 0
    resource_reserved: bool = False
    resource_plan: dict[str, Any] | None = None
    resource_usage: dict[str, Any] | None = None
    # 第一次因内存失败后，用整份总预算单独重跑过一次（记录首次失败原因）
    memory_retry: dict[str, Any] | None = None

    def public(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id, "operation": self.operation, "status": self.status,
            "created_at": self.created_at, "started_at": self.started_at,
            "finished_at": self.finished_at, "result_ready": self.result_ready,
            "error": self.error, "error_code": self.error_code,
            "retryable": self.retryable,
            "suggested_action": self.suggested_action,
            "diagnostic_id": self.diagnostic_id,
            "capability": self.payload.get("capability"),
            "resource_plan": self.resource_plan,
            "resource_usage": self.resource_usage,
            "memory_retry": self.memory_retry,
        }


class JobManager:
    def __init__(self, config: ServerConfig) -> None:
        self.config = config
        self._executor = ThreadPoolExecutor(
            max_workers=config.workers, thread_name_prefix="pixelprobe-job",
        )
        self._lock = threading.RLock()
        self._condition = threading.Condition(self._lock)
        self._jobs: dict[str, Job] = {}
        # 领取结果时关联本次进程内的媒体引用，不把源路径写入公开任务记录。
        self._result_media: OrderedDict[str, MediaRef] = OrderedDict()
        self._expired: OrderedDict[str, float] = OrderedDict()
        self._readers = 0
        self._outstanding = 0
        self._allocated_memory_bytes = 0
        self._allocated_temporary_bytes = 0
        self._root: Path | None = None
        self._closed = False
        self._owner_id = uuid.uuid4().hex
        self._owner_lease = None

    @property
    def allocated_memory_bytes(self) -> int:
        with self._lock:
            return self._allocated_memory_bytes

    @property
    def allocated_temporary_bytes(self) -> int:
        with self._lock:
            return self._allocated_temporary_bytes

    def _ensure_store(self) -> Path:
        with self._lock:
            root = self.config.prepare_artifact_root() / ".jobs"
            if root.is_symlink() or _is_reparse_point(root):
                raise PathAccessError("任务目录不能是符号链接或重解析点")
            root.mkdir(exist_ok=True)
            if self._root is None:
                from pixelprobe_mcp.storage_lock import StorageLease
                with StorageLease(root / ".maintenance.lock"):
                    self._owner_lease = StorageLease(root / f".owner-{self._owner_id}.lock")
                    self._root = root
                    self._recover_and_clean()
            return self._root

    def _record_path(self, job_id: str) -> Path:
        if re.fullmatch(r"[0-9a-f]{32}", job_id) is None:
            raise JobNotFoundError(job_id)
        return self._ensure_store() / f"{job_id}.json"

    def _write_json(self, target: Path, value: dict[str, Any]) -> str:
        temporary = target.with_suffix(f".tmp-{uuid.uuid4().hex}")
        data = (json.dumps(value, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        self._check_record_write(target, temporary, len(data))
        try:
            with temporary.open("xb") as output:
                output.write(data)
                output.flush()
                os.fsync(output.fileno())
            os.replace(temporary, target)
            return sha256(data).hexdigest()
        finally:
            temporary.unlink(missing_ok=True)

    def _check_record_write(self, target: Path, temporary: Path, size: int) -> None:
        from pixelprobe.utils.resource_budget import ResourceBudget
        budget = ResourceBudget(self.config.total_memory_bytes,
                                min(CONTROL_BYTES, self.config.total_temporary_bytes))
        identity = target.name.split(".")[0]
        for existing in job_files(target.parent, identity):
            if existing.is_file():
                budget.reserve(existing, existing.stat().st_size)
        budget.reserve(temporary, size)

    def _persist(self, job: Job) -> None:
        if job.persistent:
            record = job.public()
            if job.result_ready and job.result_sha256:
                record["result_sha256"] = job.result_sha256
            self._write_json(self._record_path(job.job_id), record)
            if job.finished_at:
                # 终态提交成功后由磁盘接管查询。提交失败时仍需保留内存中的错误状态。
                with self._lock:
                    media = job.payload.get("media_path")
                    if job.result_ready and isinstance(media, str):
                        envelope, _ = self.split_result(job.result)
                        identity = envelope._ref_identity if isinstance(envelope, ToolEnvelope) else None
                        deadline = datetime.fromisoformat(job.finished_at).timestamp() + (
                            self.config.job_retention_days * 86400
                        )
                        self._prune_media()
                        self._result_media[job.job_id] = MediaRef(media, identity, deadline)
                        if len(self._result_media) > MAX_RESULT_MEDIA:
                            self._result_media.popitem(last=False)
                    self._jobs.pop(job.job_id, None)

    def _mark_expired(self, job_id: str) -> None:
        # 只保留近期清理的 ID，进程重启后已删除的任务与未知 ID 无法区分。
        self._result_media.pop(job_id, None)
        self._expired[job_id] = time.time() + self.config.job_retention_days * 86400
        if len(self._expired) > MAX_RESULT_MEDIA:
            self._expired.popitem(last=False)

    def _prune_media(self) -> None:
        now = time.time()
        while self._result_media and next(iter(self._result_media.values())).expires < now:
            self._result_media.popitem(last=False)
        while self._expired and next(iter(self._expired.values())) < now:
            self._expired.popitem(last=False)

    def _media_ref(self, job_id: str) -> MediaRef | None:
        self._prune_media()
        ref = self._result_media.pop(job_id, None)
        if ref and ref.expires >= time.time():
            self._result_media[job_id] = ref
            return ref
        return None

    def result_media(self, job_id: str) -> str | None:
        with self._lock:
            ref = self._media_ref(job_id)
            return ref.path if ref else None

    def _recover_and_clean(self) -> None:
        assert self._root is not None
        if self._other_storage_owner():
            return
        for path in self._root.glob("*.json"):
            if re.fullmatch(r"[0-9a-f]{32}", path.stem) is None:
                continue
            try:
                value = json.loads(read_job_file(path))
                if not isinstance(value, dict) or value.get("job_id") != path.stem:
                    continue
                if value.get("status") in {"queued", "running"}:
                    value.update(status="interrupted", finished_at=_now(), result_ready=False)
                    self._write_json(path, value)
            except (OSError, ValueError, TypeError, RecursionError):
                continue

    def _other_storage_owner(self) -> bool:
        from pixelprobe_mcp.storage_lock import StorageLease
        assert self._root is not None
        for path in self._root.glob(".owner-*.lock"):
            if path.name == f".owner-{self._owner_id}.lock":
                continue
            try:
                with StorageLease(path):
                    pass
            except (OSError, ValueError):
                return True
        return False

    def _release_storage_owner(self) -> None:
        if self._closed and not self._outstanding and not self._readers and self._owner_lease is not None:
            self._owner_lease.close()
            self._owner_lease = None

    def submit(
        self, operation: str, payload: dict[str, Any], *, timeout_seconds: float,
        persistent: bool,
    ) -> Job:
        with self._lock:
            if self._closed:
                raise RuntimeError("任务调度器已关闭")
            memory, temporary = estimate_operation_resources(operation, payload)
            if "media_path" in payload or "bundle_path" in payload:
                memory = max(memory, self.config.total_memory_bytes // self.config.workers)
                if self.config.total_memory_bytes >= 128 * 1024 * 1024:
                    memory = min(memory, self.config.total_memory_bytes)
                if self.config.total_temporary_bytes >= 4 * 1024 * 1024:
                    temporary = min(temporary, self.config.total_temporary_bytes)
            if memory > self.config.total_memory_bytes or temporary > self.config.total_temporary_bytes:
                raise ResourceBudgetExceededError("MCP_RESOURCE_LIMIT：单任务资源需求超过总预算")
            capacity = self.config.workers + self.config.queue_size
            if self._outstanding >= capacity:
                raise QueueFullError("MCP_QUEUE_FULL：等待队列已满；请稍后重试")
            job = Job(uuid.uuid4().hex, operation, payload, timeout_seconds, persistent)
            job.required_memory_bytes = memory
            job.required_temporary_bytes = temporary
            self._jobs[job.job_id] = job
            self._outstanding += 1
            try:
                self._persist(job)
                job.future = self._executor.submit(self._run, job)
            except Exception:
                self._jobs.pop(job.job_id, None)
                self._outstanding -= 1
                raise
            job.queue_timer = threading.Timer(
                max(0.0, self.config.queue_timeout_seconds - (time.monotonic() - job.queued_at)),
                self._expire_queued, args=(job,),
            )
            job.queue_timer.daemon = True
            job.queue_timer.start()
            return job

    def _queue_timeout(self, job: Job) -> None:
        self._set_error(
            job, status="timeout", code="MCP_QUEUE_TIMEOUT",
            message=f"排队超过 {self.config.queue_timeout_seconds:g} 秒",
            retryable=True, action="稍后重试或减少同时提交的任务",
        )

    def _expire_queued(self, job: Job) -> None:
        with self._lock:
            if job.status != "queued" or job.future is None or not job.future.cancel():
                return
            try:
                self._queue_timeout(job)
                job.finished_at = _now()
                self._persist(job)
            except (OSError, TypeError, ValueError) as exc:
                self._set_error(
                    job, status="failed", code="MCP_STATE_COMMIT_FAILED",
                    message="排队超时状态无法持久化", retryable=True,
                    action="检查 Artifact 目录权限和磁盘空间后重试", exception=exc,
                )
            finally:
                self._outstanding -= 1
                self._condition.notify_all()

    def _apply_resource_plan(self, job: Job, plan: dict[str, Any]) -> None:
        with self._lock:
            memory, disk = int(plan["memory_bytes"]), int(plan["temporary_bytes"])
            if (memory < 0 or disk < 0 or memory > job.required_memory_bytes
                    or disk > job.required_temporary_bytes):
                raise WorkerError("MCP_RESOURCE_LIMIT：工作进程计划超出已预留预算")
            # 内存预留不随估算收缩：它就是执行期的硬上限，估算偏低也不会因此被误停；
            # 临时空间按计划收缩，让给排队中的任务
            self._allocated_temporary_bytes -= job.required_temporary_bytes - disk
            job.required_temporary_bytes = disk
            job.resource_plan = dict(plan)
            self._persist(job)
            self._condition.notify_all()

    def _run_with_memory_retry(self, job: Job) -> Any:
        """执行；因内存失败时用整份总预算单独重跑一次（做法同 Nextflow/Snakemake 的按次加大内存）。

        结果包原子提交、工作进程失败即回收，重跑不会留下半成品；只重试一次，
        非内存类失败（参数、文件损坏等）不重试。
        """
        while True:
            try:
                return run_operation_sync(
                    self.config, job.operation, job.payload,
                    timeout_seconds=job.timeout_seconds, cancel_event=job.cancel_event,
                    memory_limit_bytes=job.required_memory_bytes,
                    temporary_limit_bytes=job.required_temporary_bytes,
                    on_plan=lambda plan: self._apply_resource_plan(job, plan),
                    on_usage=lambda usage: setattr(job, "resource_usage", usage),
                )
            except WorkerError as exc:
                if (job.memory_retry is not None or not is_memory_failure(str(exc))
                        or job.required_memory_bytes >= self.config.total_memory_bytes):
                    raise
                first_failure = {
                    "reason": str(exc).partition("；")[0],
                    "memory_limit_bytes": job.required_memory_bytes,
                    "peak_worker_rss_bytes": (job.resource_usage or {}).get("peak_worker_rss_bytes"),
                }
                if not self._reserve_whole_budget(job):
                    raise
                job.memory_retry = {**first_failure,
                                    "retry_memory_limit_bytes": job.required_memory_bytes}
                job.resource_plan = None
                self._persist(job)

    def _reserve_whole_budget(self, job: Job) -> bool:
        """释放本任务原预留，等其他任务都结束后独占整份内存预算；超时或取消返回 False。

        独占可避免两个大任务同时重试再次一起超限（同 Ray "保证至少一个任务能跑完"）。
        """
        deadline = time.monotonic() + max(self.config.queue_timeout_seconds, job.timeout_seconds)
        with self._lock:
            if job.resource_reserved:
                self._allocated_memory_bytes -= job.required_memory_bytes
                job.resource_reserved = False
                self._allocated_temporary_bytes -= job.required_temporary_bytes
                self._condition.notify_all()
            while not job.cancel_event.is_set():
                if self._allocated_memory_bytes == 0 and _system_has_room(job.operation, job.payload):
                    job.required_memory_bytes = self.config.total_memory_bytes
                    self._allocated_memory_bytes += job.required_memory_bytes
                    self._allocated_temporary_bytes += job.required_temporary_bytes
                    job.resource_reserved = True
                    return True
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._condition.wait(min(remaining, 0.5))
            # 没拿到独占额度：恢复原预留，交由 finally 统一释放
            self._allocated_memory_bytes += job.required_memory_bytes
            self._allocated_temporary_bytes += job.required_temporary_bytes
            job.resource_reserved = True
            return False

    def _run(self, job: Job) -> Any:
        try:
            with self._lock:
                # 等待资源仍属于排队，按提交顺序准入。
                while not job.cancel_event.is_set():
                    remaining = self.config.queue_timeout_seconds - (time.monotonic() - job.queued_at)
                    if remaining <= 0:
                        break
                    first = next((item for item in self._jobs.values() if item.status == "queued"), None)
                    fits = (
                        self._allocated_memory_bytes + job.required_memory_bytes <= self.config.total_memory_bytes
                        and self._allocated_temporary_bytes + job.required_temporary_bytes <= self.config.total_temporary_bytes
                    )
                    if first is job and fits and _system_has_room(job.operation, job.payload):
                        break
                    # 整机空闲内存不会触发条件变量，短间隔重查
                    self._condition.wait(min(remaining, 0.5))
                if job.queue_timer is not None:
                    job.queue_timer.cancel()
                if time.monotonic() - job.queued_at >= self.config.queue_timeout_seconds:
                    self._queue_timeout(job)
                    return None
                if job.cancel_event.is_set():
                    job.status = "cancelled"
                    return None
                job.status, job.started_at = "running", _now()
                self._allocated_memory_bytes += job.required_memory_bytes
                self._allocated_temporary_bytes += job.required_temporary_bytes
                job.resource_reserved = True
                self._condition.notify_all()
            self._persist(job)
            try:
                result = self._run_with_memory_retry(job)
            except TimeoutError:
                self._set_error(
                    job, status="timeout", code="MCP_TIMEOUT",
                    message="执行超时，工作进程已回收", retryable=True,
                    action="缩小媒体范围或提高任务时限",
                )
            except WorkerError as exc:
                if str(exc).startswith("MCP_CANCELLED"):
                    job.status = "cancelled"
                else:
                    raw = str(exc)
                    code, _, message = raw.partition("：")
                    self._set_error(
                        job, status="failed", code=code or "MCP_WORKER_FAILED",
                        message=message or raw,
                        retryable=code in {
                            "MCP_WORKER_CRASHED", "MCP_INTERNAL_ERROR",
                            "MEDIA_CHANGED_DURING_ANALYSIS",
                        },
                        action="检查诊断日志、输入文件与资源配置后重试",
                        exception=exc,
                    )
            except Exception as exc:
                self._set_error(
                    job, status="failed", code="MCP_WORKER_FAILED",
                    message="工作进程执行失败", retryable=True,
                    action="检查诊断日志后重试", exception=exc,
                )
            else:
                job.result = result
                if job.persistent:
                    try:
                        self._save_result(job)
                    except (OSError, TypeError, ValueError):
                        self._set_error(
                            job, status="failed", code="MCP_RESULT_COMMIT_FAILED",
                            message="结果未能原子提交", retryable=True,
                            action="检查 Artifact 目录权限和磁盘空间后重试",
                        )
                        job.result = None
                        job.result_ready = False
            # Future 同样会保留返回值，持久任务只通过 result() 从磁盘领取。
            return None if job.persistent else job.result
        except (OSError, TypeError, ValueError) as exc:
            self._set_error(
                job, status="failed", code="MCP_STATE_COMMIT_FAILED",
                message="任务状态无法持久化", retryable=True,
                action="检查 Artifact 目录权限和磁盘空间后重试", exception=exc,
            )
            return None
        finally:
            with self._lock:
                try:
                    # 取消与最终状态提交使用同一把锁；取消先到则不发布结果。
                    if job.cancel_event.is_set():
                        job.status = "cancelled"
                        job.result_ready = False
                        job.result = None
                    elif job.status == "running":
                        job.status, job.result_ready = "succeeded", True
                    job.finished_at = _now()
                    self._persist(job)
                except (OSError, TypeError, ValueError) as exc:
                    job.result_ready = False
                    job.result = None
                    self._set_error(
                        job, status="failed", code="MCP_STATE_COMMIT_FAILED",
                        message="最终任务状态未能原子提交", retryable=True,
                        action="检查 Artifact 目录权限和磁盘空间后重试", exception=exc,
                    )
                finally:
                    if job.persistent:
                        job.result = None
                    if job.resource_reserved:
                        self._allocated_memory_bytes -= job.required_memory_bytes
                        self._allocated_temporary_bytes -= job.required_temporary_bytes
                        job.resource_reserved = False
                    self._outstanding -= 1
                    self._condition.notify_all()
                    self._release_storage_owner()

    def _set_error(
        self,
        job: Job,
        *,
        status: str,
        code: str,
        message: str,
        retryable: bool,
        action: str,
        exception: BaseException | None = None,
    ) -> None:
        diagnostic_id = record_diagnostic(
            self.config, code=code, operation=job.operation,
            exception_type=type(exception).__name__ if exception else None,
        )
        job.status = status
        job.error_code = code
        job.retryable = retryable
        job.suggested_action = action
        job.diagnostic_id = diagnostic_id
        job.error = actionable_error(
            code, message, retryable=retryable, action=action,
            diagnostic_id=diagnostic_id,
        )

    @staticmethod
    def split_result(value: Any) -> tuple[Any, list[tuple[str, bytes]]]:
        """工作进程结果可能是 (响应, [(图片名, PNG 字节), ...]) 或单独的响应。"""
        if isinstance(value, tuple) and len(value) == 2 and isinstance(value[1], list):
            return value[0], value[1]
        return value, []

    def _save_result(self, job: Job) -> None:
        root = self._ensure_store()
        result, images = self.split_result(job.result)
        if isinstance(result, BaseModel):
            result = result.model_dump(mode="json")
        # 先写图片，再写引用它们的结果记录；结果记录写成功才算提交
        for number, (_, image) in enumerate(images):
            target = root / f"{job.job_id}.{number}.png"
            temporary = target.with_suffix(f".tmp-{uuid.uuid4().hex}")
            self._check_record_write(target, temporary, len(image))
            try:
                with temporary.open("xb") as output:
                    output.write(image)
                    output.flush()
                    os.fsync(output.fileno())
                os.replace(temporary, target)
            finally:
                temporary.unlink(missing_ok=True)
        job.result_sha256 = self._write_json(root / f"{job.job_id}.result.json", {
            "result": result,
            "paired": isinstance(job.result, tuple) and len(job.result) == 2
                      and isinstance(job.result[1], list),
            "images": [
                {"name": name, "sha256": sha256(image).hexdigest()} for name, image in images
            ],
        })

    async def wait(self, job: Job) -> Any:
        try:
            while True:
                with self._lock:
                    if job.future is None or job.future.done():
                        if job.status != "succeeded":
                            raise WorkerError(job.error or f"MCP_{job.status.upper()}：任务未完成")
                        if not job.persistent:
                            return job.result
                        break
                await anyio.sleep(0.01)
            # Future 完成时终态已经提交；不要在事件循环或调度锁中读取大文件。
            try:
                value, _ = await anyio.to_thread.run_sync(self.claim, job.job_id, abandon_on_cancel=True)
            except JobNotFoundError as exc:
                raise WorkerError("MCP_JOB_NOT_FOUND：任务记录已不存在") from exc
            return value
        except anyio.get_cancelled_exc_class():
            if not job.persistent:
                self.cancel(job.job_id)
            raise
        finally:
            if not job.persistent:
                with self._lock:
                    self._jobs.pop(job.job_id, None)

    @contextmanager
    def _reading(self):
        # 与维护的准入检查共用锁，磁盘读取、解析和哈希校验在锁外并行。
        with self._lock:
            self._readers += 1
        try:
            yield
        except (OSError, PathAccessError) as exc:
            raise _storage_error() from exc
        finally:
            with self._lock:
                self._readers -= 1
                self._release_storage_owner()

    def get(self, job_id: str) -> Job | dict[str, Any]:
        with self._reading():
            value = self._get(job_id)
            if isinstance(value, dict):
                value.pop("result_sha256", None)
            return value

    def status(self, job_id: str) -> dict[str, Any]:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is not None:
                return job.public()
        value = self.get(job_id)
        return value.public() if isinstance(value, Job) else value

    def _get(self, job_id: str) -> Job | dict[str, Any]:
        with self._lock:
            if job_id in self._jobs:
                return self._jobs[job_id]
        path = self._record_path(job_id)
        try:
            record = json.loads(read_job_file(path))
            if (not isinstance(record, dict) or record.get("job_id") != job_id
                    or not isinstance(record.get("operation"), str)
                    or not isinstance(record.get("result_ready"), bool)
                    or record.get("status") not in {
                        "queued", "running", "failed", "timeout", "cancelled", "interrupted", "succeeded"
                    }):
                raise ValueError
            if record["result_ready"] != (record["status"] == "succeeded"):
                raise ValueError
            if record["status"] not in {"queued", "running"}:
                if not isinstance(record.get("finished_at"), str):
                    raise ValueError
                if is_expired(record, time.time() - self.config.job_retention_days * 86400):
                    with self._lock:
                        self._result_media.pop(job_id, None)
                    raise _expired_error()
            return record
        except FileNotFoundError as exc:
            with self._lock:
                self._result_media.pop(job_id, None)
                self._prune_media()
                if job_id in self._expired:
                    raise _expired_error() from exc
            raise JobNotFoundError(job_id) from exc
        except (ValueError, TypeError, RecursionError, OverflowError) as exc:
            raise WorkerError("MCP_JOB_INVALID：任务记录损坏，请重新提交") from exc

    def cancel(self, job_id: str) -> dict[str, Any]:
        with self._lock:
            if job_id in self._jobs:
                return self._cancel(job_id)
        return self.status(job_id)

    def _cancel(self, job_id: str) -> dict[str, Any]:
        value = self._jobs[job_id]
        if value.status in {"queued", "running"}:
            value.cancel_event.set()
            self._condition.notify_all()
            if value.future is not None and value.future.cancel():
                if value.queue_timer is not None:
                    value.queue_timer.cancel()
                value.status, value.finished_at = "cancelled", _now()
                self._outstanding -= 1
                self._persist(value)
        return value.public()

    def maintain_storage(self, *, dry_run: bool = True) -> dict[str, Any]:
        from pixelprobe_mcp.maintenance import maintain
        from pixelprobe_mcp.storage_lock import StorageLease
        with self._lock:
            root = self._ensure_store()
            with StorageLease(root / ".maintenance.lock"):
                return maintain(self, dry_run=dry_run)

    def result(self, job_id: str) -> tuple[Any, list[tuple[str, bytes]]]:
        value, _ = self.claim(job_id)
        return self.split_result(value)

    def claim(self, job_id: str) -> tuple[Any, MediaRef | None]:
        """同一读操作内快照任务和媒体关联，结果仅由本次调用持有。"""
        with self._reading():
            value = self._get(job_id)
            with self._lock:
                public = value.public() if isinstance(value, Job) else value
                media = self._media_ref(job_id) if public["operation"] == "capability" else None
            return self._result(public, value), media

    def _result(self, public: dict[str, Any], value: Job | dict[str, Any]) -> Any:
        job_id = public["job_id"]
        if public["status"] != "succeeded" or not public["result_ready"]:
            status = public["status"]
            if status in {"queued", "running"}:
                detail = f"任务仍在{'排队' if status == 'queued' else '运行'}，请稍后再领取"
            elif status == "succeeded":
                detail = "任务已完成但结果尚未提交，请稍后再领取"
            else:
                # 终态失败/取消/超时/中断永远不会产生结果，提示不能让调用方以为等待即可
                detail = f"任务状态为 {status}，不会产生结果；请查看任务的 error 或重新提交"
            raise WorkerError(f"MCP_JOB_NOT_READY：{detail}")
        if isinstance(value, Job) and not value.persistent:
            result, images = self.split_result(value.result)
            if isinstance(result, BaseModel):
                result = result.model_dump(mode="json")
            return result, images
        root = self._root
        assert root is not None
        result_path = root / f"{job_id}.result.json"
        try:
            raw = read_job_file(result_path)
            digest = value.result_sha256 if isinstance(value, Job) else value.get("result_sha256")
            if digest is not None and sha256(raw).hexdigest() != digest:
                raise ValueError("结果摘要不符")
            remaining = CONTROL_BYTES - len(raw)
            stored = json.loads(raw)
            if (not isinstance(stored, dict) or "result" not in stored
                    or not isinstance(stored.get("images"), list)
                    or not isinstance(stored.get("paired", True), bool)):
                raise ValueError
            images: list[tuple[str, bytes]] = []
            for number, record in enumerate(stored["images"]):
                if not isinstance(record, dict) or not isinstance(record["name"], str):
                    raise ValueError
                path = root / f"{job_id}.{number}.png"
                image = read_job_file(path, remaining)
                remaining -= len(image)
                if sha256(image).hexdigest() != record["sha256"]:
                    raise ValueError("图片结果校验失败")
                images.append((record["name"], image))
            if stored.get("paired", bool(images)):
                return stored["result"], images
            if images:
                raise ValueError
            return stored["result"]
        except (FileNotFoundError, ValueError, KeyError, TypeError, RecursionError) as exc:
            raise WorkerError("MCP_RESULT_INVALID：结果缺失或损坏，请重新提交任务") from exc

    def shutdown(self, *, wait: bool = False) -> None:
        """停止接收任务，并通知仍在排队或运行的工作进程退出。"""
        with self._lock:
            self._closed = True
            for job in list(self._jobs.values()):
                try:
                    self._cancel(job.job_id)
                except OSError:
                    # 单条状态写入失败不能阻止其他工作进程收到取消。
                    continue
        self._executor.shutdown(wait=wait, cancel_futures=False)
        with self._lock:
            self._release_storage_owner()
