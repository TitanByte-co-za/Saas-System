import csv
import io
from datetime import timedelta
from pathlib import PurePath

from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import IntegrityError, transaction
from django.db.models.functions import Lower
from django.utils import timezone

from .models import Party, PartyImportBatch
from .services import CommerceError, _authorize

MAX_PARTY_IMPORT_BYTES=5*1024*1024
MAX_PARTY_IMPORT_ROWS=500
EXPECTED_COLUMNS=("name","email","phone","status")


def parse_party_directory_csv(content,*,organization,kind):
    if kind not in Party.Kind.values:
        raise CommerceError("Choose customers or suppliers for this import.")
    if len(content)>MAX_PARTY_IMPORT_BYTES:
        raise CommerceError("CSV files can be no larger than 5 MB.")
    try:
        text=content.decode("utf-8-sig")
        if "\x00" in text:
            raise CommerceError("The CSV contains invalid characters.")
        reader=csv.reader(io.StringIO(text,newline=""),strict=True)
        headers=next(reader,None)
        if not headers:
            raise CommerceError("The CSV file is empty.")
        normalized=[header.strip().casefold() for header in headers]
        if len(normalized)!=len(set(normalized)) or set(normalized)!=set(EXPECTED_COLUMNS):
            raise CommerceError("Use the directory export columns: name, email, phone, status.")
        indexes={key:normalized.index(key) for key in EXPECTED_COLUMNS}
        seen=set()
        results=[]
        for line_number,values in enumerate(reader,start=2):
            if not any(str(value).strip() for value in values):
                continue
            if len(results)>=MAX_PARTY_IMPORT_ROWS:
                raise CommerceError(f"A CSV file may contain at most {MAX_PARTY_IMPORT_ROWS} contact rows.")
            errors=[]
            if len(values)>len(headers) and any(str(value).strip() for value in values[len(headers):]):
                errors.append("This row contains data beyond the exported columns.")
            row={key:(values[index].strip() if index<len(values) else "") for key,index in indexes.items()}
            if not row["name"]:
                errors.append("Name is required.")
            elif len(row["name"])>180:
                errors.append("Name must be 180 characters or fewer.")
            normalized_name=row["name"].lower()
            if normalized_name and normalized_name in seen:
                errors.append("This name appears more than once in the file.")
            if normalized_name:
                seen.add(normalized_name)
            if len(row["email"])>254:
                errors.append("Email must be 254 characters or fewer.")
            elif row["email"]:
                try:
                    validate_email(row["email"])
                except ValidationError:
                    errors.append("Enter a valid email address or leave it blank.")
            if len(row["phone"])>40:
                errors.append("Phone must be 40 characters or fewer.")
            if row["status"].casefold() not in ("active","archived"):
                errors.append("Status must be active or archived.")
            row["status"]=row["status"].casefold()
            results.append({"line_number":line_number,"data":row,"errors":errors})
        if not results:
            raise CommerceError("The CSV has no contact rows.")
        candidate_names={row["data"]["name"].lower() for row in results if row["data"]["name"]}
        existing=set(Party.objects.filter(organization=organization,kind=kind).annotate(
            normalized_name=Lower("name"),
        ).filter(normalized_name__in=candidate_names).values_list("normalized_name",flat=True))
        for result in results:
            if result["data"]["name"].lower() in existing:
                result["errors"].append("A customer or supplier with this name already exists in the workspace.")
        return results
    except UnicodeDecodeError as error:
        raise CommerceError("CSV files must use UTF-8 encoding.") from error
    except csv.Error as error:
        raise CommerceError("The CSV structure is invalid or a field is too large.") from error


@transaction.atomic
def create_party_import_preview(*,organization,actor,kind,content,file_name):
    _authorize(organization,actor)
    rows=parse_party_directory_csv(content,organization=organization,kind=kind)
    return PartyImportBatch.objects.create(
        organization=organization,created_by=actor,kind=kind,
        file_name=PurePath(file_name).name[:255] or "contacts.csv",rows=rows,
        expires_at=timezone.now()+timedelta(days=30),
    )


@transaction.atomic
def commit_party_import(*,organization,actor,batch_id):
    _authorize(organization,actor)
    batch=PartyImportBatch.objects.select_for_update().filter(organization=organization,pk=batch_id).first()
    if batch is None:
        raise CommerceError("This import preview is unavailable.")
    if batch.status==PartyImportBatch.Status.COMPLETED:
        return batch,False
    if batch.status!=PartyImportBatch.Status.PREVIEW:
        raise CommerceError("This import preview was discarded.")
    if batch.expires_at<=timezone.now():
        batch.status=PartyImportBatch.Status.EXPIRED
        batch.rows=[]
        batch.save(update_fields=("status","rows"))
        return batch,False
    if any(row.get("errors") for row in batch.rows):
        raise CommerceError("Fix the listed rows by uploading a corrected file before importing.")
    names=[row["data"]["name"] for row in batch.rows]
    candidate_names={name.lower() for name in names}
    existing=set(Party.objects.filter(organization=organization,kind=batch.kind).annotate(
        normalized_name=Lower("name"),
    ).filter(normalized_name__in=candidate_names).values_list("normalized_name",flat=True))
    if any(name.lower() in existing for name in names):
        raise CommerceError("A matching contact was added after preview. Upload a fresh file and review it again.")
    records=[Party(
        organization=organization,kind=batch.kind,name=row["data"]["name"],
        email=row["data"]["email"],phone=row["data"]["phone"],
        is_archived=row["data"]["status"]=="archived",
    ) for row in batch.rows]
    try:
        with transaction.atomic():
            Party.objects.bulk_create(records)
    except IntegrityError as error:
        raise CommerceError("A matching contact was added during import. No rows were imported; upload a fresh file.") from error
    batch.status=PartyImportBatch.Status.COMPLETED
    batch.completed_at=timezone.now()
    batch.rows=[]
    batch.save(update_fields=("status","completed_at","rows"))
    return batch,True


@transaction.atomic
def discard_party_import(*,organization,actor,batch_id):
    _authorize(organization,actor)
    batch=PartyImportBatch.objects.select_for_update().filter(organization=organization,pk=batch_id).first()
    if batch is None:
        raise CommerceError("This import preview is unavailable.")
    if batch.status!=PartyImportBatch.Status.PREVIEW:
        raise CommerceError("Only an unfinished preview can be discarded.")
    batch.status=PartyImportBatch.Status.DISCARDED
    batch.rows=[]
    batch.save(update_fields=("status","rows"))
    return batch
