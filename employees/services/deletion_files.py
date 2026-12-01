import logging
import os
import stat
from collections import Counter
from pathlib import Path, PurePosixPath

from django.apps import apps
from django.core.exceptions import SuspiciousFileOperation
from django.core.files.storage import FileSystemStorage, default_storage
from django.db import models, transaction

from ..models import EmployeeFileCleanup

logger = logging.getLogger(__name__)
Status = EmployeeFileCleanup.Status
UPLOAD_PREFIXES = ("employees/photos/", "employees/certifications/", "employee_requests/")


def file_references(excluded=None):
    """Resolve references across model fields, including other apps and alternate local paths."""
    excluded = excluded or {}
    paths = set()
    for model in apps.get_models():
        for field in model._meta.concrete_fields:
            if not isinstance(field, models.FileField):
                continue
            if not isinstance(field.storage, FileSystemStorage):
                raise ValueError("File references cannot be verified across configured storage backends.")
            names = model._base_manager.exclude(pk__in=excluded.get(model, ())).exclude(
                **{field.name: ""}
            ).values_list(field.name, flat=True)
            for name in names.iterator():
                if name:
                    try:
                        paths.add(os.path.normcase(str(Path(field.storage.path(name)).resolve())))
                    except SuspiciousFileOperation:
                        # This reference points outside its configured storage namespace.
                        continue
    return paths


def managed_path(name):
    if (
        not isinstance(default_storage, FileSystemStorage)
        or not name.startswith(UPLOAD_PREFIXES)
        or ".." in PurePosixPath(name).parts
        or "\\" in name
    ):
        raise ValueError("Unsupported upload path or storage backend.")
    path = Path(default_storage.path(name))
    root = Path(default_storage.location).resolve()
    if not path.is_relative_to(root) or path.resolve() != path:
        raise ValueError("The upload path uses a symbolic link.")
    return path


def fingerprint(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("Upload is not an exclusively linked regular file.")
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def plan_files(names, owned):
    if not names:
        return {}, {}
    try:
        references = file_references(owned)
    except (OSError, RuntimeError, ValueError):
        return {}, {"Storage or references could not be verified": len(names)}
    eligible = {}
    other = Counter()
    seen_paths = set()
    for name in sorted(names):
        try:
            path = managed_path(name)
            canonical = os.path.normcase(str(path))
            if canonical in seen_paths:
                continue
            seen_paths.add(canonical)
            if canonical in references:
                other["Shared with surviving records"] += 1
            else:
                eligible[name] = fingerprint(path)
        except FileNotFoundError:
            other["Already absent"] += 1
        except (OSError, RuntimeError, ValueError, SuspiciousFileOperation):
            other["Unsupported path, storage, or file type. Retained for safety"] += 1
    return eligible, dict(other)


def clean_file(task_id):
    with transaction.atomic():
        task = EmployeeFileCleanup.objects.select_for_update().get(pk=task_id)
        if task.status != Status.PENDING:
            return task.status
        try:
            path = managed_path(task.name)
            if os.path.normcase(str(path)) in file_references():
                result = Status.RETAINED
            elif fingerprint(path) != task.fingerprint:
                result = Status.RETAINED
            else:
                # unlink refuses directories even if the path changes after inspection.
                path.unlink()
                result = Status.REMOVED
        except FileNotFoundError:
            result = Status.REMOVED
        except (OSError, RuntimeError, ValueError, SuspiciousFileOperation):
            logger.warning("Employee upload cleanup is pending for task %s", task_id)
            return Status.PENDING
        task.status = result
        task.name = ""
        task.fingerprint = []
        task.save(update_fields=["status", "name", "fingerprint"])
        return result


def queue_file_cleanup(files):
    ids = [
        EmployeeFileCleanup.objects.create(name=name, fingerprint=identity).pk
        for name, identity in files.items()
    ]
    for task_id in ids:
        transaction.on_commit(lambda task_id=task_id: clean_file(task_id), robust=True)
    return ids
