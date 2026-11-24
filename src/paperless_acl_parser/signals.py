"""Queue OCR completion after a native fallback document commits."""

import logging
import os

from paperless_acl_parser import legacy_marker
from paperless_acl_parser.events import build_event, enqueue

logger = logging.getLogger(__name__)


def register():
    from documents.signals import document_consumption_finished

    document_consumption_finished.connect(
        on_document_finished, weak=False, dispatch_uid="paperless_acl_parser.legacy_ocr_completed",
    )


def read_permissions(document):
    from guardian.shortcuts import get_groups_with_perms, get_users_with_perms

    perm = "view_document"
    users = get_users_with_perms(
        document, with_group_users=False, with_superusers=False,
        only_with_perms_in=[perm],
    )
    groups = get_groups_with_perms(document, attach_perms=True)
    permissions = {
        "viewer_user_ids": sorted(user.pk for user in users),
        "viewer_group_ids": sorted(group.pk for group, perms in groups.items() if perm in perms),
    }
    if document.owner_id is not None:
        permissions["owner_user_id"] = document.owner_id
    return permissions


def on_document_finished(sender, document, original_file=None, **kwargs):
    directory = os.environ.get("PAPERLESS_OCR_EVENT_OUTBOX_DIR")
    if not directory or original_file is None:
        return

    try:
        from django.db import transaction
        from paperless_acl_parser.parser import _marker_dir

        marker_dir = _marker_dir()
        checksum = legacy_marker.file_md5(original_file)
        marker = legacy_marker.read_marker(marker_dir, checksum)
        if marker is None:
            return

        def save_event():
            try:
                document.refresh_from_db()
                permissions = read_permissions(document.root_document or document)
                body = build_event(document, marker, permissions)
                message_id = enqueue(directory, body)
                legacy_marker.clear_marker(marker_dir, checksum)
                logger.info(
                    "Queued legacy OcrCompleted document_id=%s message_id=%s correlation_id=%s",
                    document.pk, message_id, marker["correlation_id"],
                )
            except Exception:
                logger.exception("Could not queue legacy OcrCompleted document_id=%s", document.pk)

        transaction.on_commit(save_event, using=document._state.db)
    except Exception:
        logger.exception("Could not prepare legacy OcrCompleted document_id=%s", document.pk)
