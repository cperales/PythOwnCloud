"""
S3 XML response builders for S3-compatible API.

Uses xml.etree.ElementTree to build valid S3 XML responses.
"""

import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from typing import Optional


def placeholder_etag(size: int, modified_at: datetime) -> str:
    """The ETag of a file whose MD5 is unknown: its size and time.

    The "-" keeps clients from comparing it with the MD5 of what they download.
    """
    return f"{size:x}-{int(modified_at.timestamp() * 1_000_000):x}"


def _format_iso8601(dt) -> str:
    """Format datetime (or ISO string) as ISO 8601 with Z suffix."""
    if isinstance(dt, str):
        dt = datetime.fromisoformat(dt.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def build_list_buckets(owner: str) -> str:
    """Build ListBuckets XML response (single bucket: storage)."""
    root = ET.Element("ListAllMyBucketsResult")
    root.set("xmlns", "http://s3.amazonaws.com/doc/2006-03-01/")

    owner_elem = ET.SubElement(root, "Owner")
    ET.SubElement(owner_elem, "ID").text = owner
    ET.SubElement(owner_elem, "DisplayName").text = owner

    buckets = ET.SubElement(root, "Buckets")
    bucket = ET.SubElement(buckets, "Bucket")
    ET.SubElement(bucket, "Name").text = "storage"
    ET.SubElement(bucket, "CreationDate").text = _format_iso8601(
        datetime(2025, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
    )

    return ET.tostring(root, encoding="unicode")


def build_list_objects_v2(
    bucket: str,
    prefix: str,
    delimiter: Optional[str],
    objects: list,
    common_prefixes: list,
    key_count: int,
    max_keys: int = 1000,
    is_truncated: bool = False,
    next_continuation_token: Optional[str] = None,
    v1_marker: Optional[str] = None,
    next_marker: Optional[str] = None,
) -> str:
    """
    Build ListObjectsV2 XML response (plus V1 Marker/NextMarker for V1 requests).

    Args:
        bucket: Bucket name
        prefix: Current prefix
        delimiter: Current delimiter (or None for flat listing)
        objects: Files to list (StoredFile)
        common_prefixes: List of directory prefixes (strings)
        key_count: Number of items in Contents + CommonPrefixes
        max_keys: Max keys parameter (default 1000)
        is_truncated: Whether more results are available
        next_continuation_token: Base64-encoded cursor for next page (if truncated)
        v1_marker: The request's marker, echoed for ListObjects V1 (None for V2)
        next_marker: Last key of a truncated V1 page, where the next page starts
    """
    root = ET.Element("ListBucketResult")
    root.set("xmlns", "http://s3.amazonaws.com/doc/2006-03-01/")

    ET.SubElement(root, "Name").text = bucket
    ET.SubElement(root, "Prefix").text = prefix if prefix else ""
    if delimiter:
        ET.SubElement(root, "Delimiter").text = delimiter
    ET.SubElement(root, "KeyCount").text = str(key_count)
    ET.SubElement(root, "MaxKeys").text = str(max_keys)
    ET.SubElement(root, "IsTruncated").text = "true" if is_truncated else "false"

    # NextContinuationToken: S3Drive (and AWS SDK) require this to advance pagination
    if is_truncated and next_continuation_token:
        ET.SubElement(root, "NextContinuationToken").text = next_continuation_token
    if v1_marker is not None:
        ET.SubElement(root, "Marker").text = v1_marker
    if is_truncated and next_marker:
        ET.SubElement(root, "NextMarker").text = next_marker

    # Contents: individual files
    for obj in objects:
        contents = ET.SubElement(root, "Contents")
        ET.SubElement(contents, "Key").text = obj.path
        ET.SubElement(contents, "LastModified").text = _format_iso8601(obj.modified_at)
        etag = obj.md5 or placeholder_etag(obj.size, obj.modified_at)
        ET.SubElement(contents, "ETag").text = f'"{etag}"'
        ET.SubElement(contents, "Size").text = str(obj.size)
        ET.SubElement(contents, "StorageClass").text = "STANDARD"

    # CommonPrefixes: subdirectories
    for prefix_str in common_prefixes:
        cp = ET.SubElement(root, "CommonPrefixes")
        ET.SubElement(cp, "Prefix").text = prefix_str

    return ET.tostring(root, encoding="unicode")


def build_error(code: str, message: str, key: Optional[str] = None, request_id: str = "req-001") -> str:
    """Build S3 error XML response."""
    root = ET.Element("Error")
    ET.SubElement(root, "Code").text = code
    ET.SubElement(root, "Message").text = message
    if key:
        ET.SubElement(root, "Key").text = key
    ET.SubElement(root, "RequestId").text = request_id

    return ET.tostring(root, encoding="unicode")


def build_error_with_details(
    code: str,
    message: str,
    key: Optional[str] = None,
    request_id: str = "req-001",
    extra: Optional[dict] = None,
) -> str:
    """Build S3 error XML response with optional extra elements (e.g., PartNumber, ActualSize)."""
    root = ET.Element("Error")
    ET.SubElement(root, "Code").text = code
    ET.SubElement(root, "Message").text = message
    if key:
        ET.SubElement(root, "Key").text = key
    ET.SubElement(root, "RequestId").text = request_id
    if extra:
        for tag, value in extra.items():
            ET.SubElement(root, tag).text = str(value)

    return ET.tostring(root, encoding="unicode")


def build_initiate_multipart(bucket: str, key: str, upload_id: str) -> str:
    """Build InitiateMultipartUpload XML response."""
    root = ET.Element("InitiateMultipartUploadResult")
    root.set("xmlns", "http://s3.amazonaws.com/doc/2006-03-01/")

    ET.SubElement(root, "Bucket").text = bucket
    ET.SubElement(root, "Key").text = key
    ET.SubElement(root, "UploadId").text = upload_id

    return ET.tostring(root, encoding="unicode")


def build_complete_multipart(bucket: str, key: str, etag: str, location: str = "") -> str:
    """Build CompleteMultipartUpload XML response."""
    root = ET.Element("CompleteMultipartUploadResult")
    root.set("xmlns", "http://s3.amazonaws.com/doc/2006-03-01/")

    if location:
        ET.SubElement(root, "Location").text = location
    ET.SubElement(root, "Bucket").text = bucket
    ET.SubElement(root, "Key").text = key
    ET.SubElement(root, "ETag").text = etag

    return ET.tostring(root, encoding="unicode")


def build_list_parts(bucket: str, key: str, upload_id: str, parts: list) -> str:
    """
    Build ListParts XML response.

    Args:
        bucket: Bucket name
        key: Object key
        upload_id: Multipart upload ID
        parts: List of parts (dicts with: part_number, size, etag, modified_at)
    """
    root = ET.Element("ListPartsResult")
    root.set("xmlns", "http://s3.amazonaws.com/doc/2006-03-01/")

    ET.SubElement(root, "Bucket").text = bucket
    ET.SubElement(root, "Key").text = key
    ET.SubElement(root, "UploadId").text = upload_id

    for part in parts:
        part_elem = ET.SubElement(root, "Part")
        ET.SubElement(part_elem, "PartNumber").text = str(part["part_number"])
        ET.SubElement(part_elem, "LastModified").text = _format_iso8601(part.get("modified_at", datetime.now(tz=timezone.utc)))
        ET.SubElement(part_elem, "ETag").text = part["etag"]
        ET.SubElement(part_elem, "Size").text = str(part["size"])

    return ET.tostring(root, encoding="unicode")


def build_abort_multipart() -> str:
    """Build empty response for AbortMultipartUpload (204 No Content returns no body)."""
    return ""


def build_copy_object(etag: str, last_modified: datetime) -> str:
    """Build CopyObject XML response."""
    root = ET.Element("CopyObjectResult")
    root.set("xmlns", "http://s3.amazonaws.com/doc/2006-03-01/")

    ET.SubElement(root, "LastModified").text = _format_iso8601(last_modified)
    ET.SubElement(root, "ETag").text = f'"{etag}"'

    return ET.tostring(root, encoding="unicode")


def _local_name(tag: str) -> str:
    """A tag without its {namespace}: clients send DeleteObjects bodies with and without one."""
    return tag.rsplit("}", 1)[-1]


def parse_delete_objects(body: bytes) -> tuple[list[str], bool]:
    """Parse a DeleteObjects body: (keys, quiet).

    Raises ValueError when the body is not a <Delete> document or an <Object>
    has no <Key>. <VersionId> is ignored: the bucket has no versioning.
    """
    try:
        root = ET.fromstring(body)
    except ET.ParseError as e:
        raise ValueError(f"Invalid XML: {e}") from None
    if _local_name(root.tag) != "Delete":
        raise ValueError("The root element must be <Delete>")

    keys: list[str] = []
    quiet = False
    for child in root:
        name = _local_name(child.tag)
        if name == "Quiet":
            quiet = (child.text or "").strip().lower() == "true"
        elif name == "Object":
            key = next((e.text for e in child if _local_name(e.tag) == "Key"), None)
            if not key:
                raise ValueError("Each <Object> needs a <Key>")
            keys.append(key)
    return keys, quiet


def build_delete_result(
    deleted: list[str], errors: list[tuple[str, str, str]], quiet: bool = False
) -> str:
    """Build DeleteObjects XML response.

    errors holds (key, code, message). Quiet mode lists only the errors.
    """
    root = ET.Element("DeleteResult")
    root.set("xmlns", "http://s3.amazonaws.com/doc/2006-03-01/")

    if not quiet:
        for key in deleted:
            ET.SubElement(ET.SubElement(root, "Deleted"), "Key").text = key
    for key, code, message in errors:
        error = ET.SubElement(root, "Error")
        ET.SubElement(error, "Key").text = key
        ET.SubElement(error, "Code").text = code
        ET.SubElement(error, "Message").text = message

    return ET.tostring(root, encoding="unicode")
