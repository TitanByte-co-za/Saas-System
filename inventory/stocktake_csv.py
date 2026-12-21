import csv
import io
from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.db.models import Max

from accounts.models import Membership
from catalog.models import ProductCode
from .models import StockBalance, StockMovement, Stocktake, StocktakeLine
from .services import StockError

MAX_WORKSHEET_BYTES=5*1024*1024
# Keep worksheet processing inside the 5 MB upload bound while allowing normal
# multi-thousand-item catalogues to finish a single offline stocktake pass.
MAX_COUNT_ROWS=5000
WORKSHEET_COLUMNS=("stocktake_id","stock_code","product_name","unit","expected_at_start","counted_at_export","physical_count")


def _safe_cell(value):
    text=str(value if value is not None else "")
    return "'"+text if text.lstrip().startswith(("=","+","-","@","\t","\r")) else text


def stocktake_worksheet_csv(*,organization,stocktake):
    if stocktake.organization_id!=organization.pk:
        raise StockError("Stocktake is unavailable in this organization.")
    output=io.StringIO(newline="")
    writer=csv.writer(output)
    writer.writerow(WORKSHEET_COLUMNS)
    lines=stocktake.lines.select_related("product").prefetch_related("product__codes").order_by("product__name","product_id")
    for line in lines:
        writer.writerow((
            str(stocktake.pk),_safe_cell(line.product.primary_code),_safe_cell(line.product.name),_safe_cell(line.product.unit),
            format(line.expected_quantity,"f"),"" if line.counted_quantity is None else format(line.counted_quantity,"f"),
            "" if line.counted_quantity is None else format(line.counted_quantity,"f"),
        ))
    return output.getvalue()


def parse_stocktake_worksheet(*,organization,stocktake,content):
    if len(content)>MAX_WORKSHEET_BYTES:
        raise StockError("Stocktake worksheets can be no larger than 5 MB.")
    try:
        text=content.decode("utf-8-sig")
        if "\x00" in text:
            raise StockError("The stocktake worksheet contains invalid characters.")
        reader=csv.reader(io.StringIO(text,newline=""),strict=True)
        headers=next(reader,None)
        if not headers:
            raise StockError("The stocktake worksheet is empty.")
        normalized=[value.strip().casefold() for value in headers]
        if len(normalized)!=len(set(normalized)) or set(normalized)!=set(WORKSHEET_COLUMNS):
            raise StockError("Use the downloaded stocktake worksheet columns without renaming or removing headings.")
        indexes={column:normalized.index(column) for column in WORKSHEET_COLUMNS}
        candidates=[]
        for row_number,values in enumerate(reader,start=2):
            if not any(str(value).strip() for value in values):
                continue
            if len(values)>len(headers) and any(str(value).strip() for value in values[len(headers):]):
                raise StockError(f"CSV row {row_number} has data beyond the worksheet columns.")
            raw_stocktake_id=(values[indexes["stocktake_id"]] if indexes["stocktake_id"]<len(values) else "").strip()
            try:
                file_stocktake_id=int(raw_stocktake_id)
            except (TypeError,ValueError):
                raise StockError(f"CSV row {row_number} has an invalid stocktake reference.")
            if file_stocktake_id!=stocktake.pk:
                raise StockError(f"CSV row {row_number} belongs to a different stocktake. Download the worksheet for this count.")
            code="".join((values[indexes["stock_code"]] if indexes["stock_code"]<len(values) else "").split()).upper()
            expected_raw=(values[indexes["expected_at_start"]] if indexes["expected_at_start"]<len(values) else "").strip()
            baseline_raw=(values[indexes["counted_at_export"]] if indexes["counted_at_export"]<len(values) else "").strip()
            quantity=(values[indexes["physical_count"]] if indexes["physical_count"]<len(values) else "").strip()
            if not code and not quantity:
                continue
            if not code:
                raise StockError(f"CSV row {row_number} has a count but no stock code.")
            if not quantity:
                continue
            try:
                counted=Decimal(quantity)
            except (InvalidOperation,TypeError,ValueError) as error:
                raise StockError(f"CSV row {row_number} has an invalid physical count.") from error
            try:
                expected=Decimal(expected_raw)
            except (InvalidOperation,TypeError,ValueError) as error:
                raise StockError(f"CSV row {row_number} has an invalid expected quantity.") from error
            try:
                baseline=Decimal(baseline_raw) if baseline_raw else None
            except (InvalidOperation,TypeError,ValueError) as error:
                raise StockError(f"CSV row {row_number} has an invalid count-at-download value.") from error
            if not counted.is_finite() or counted<0 or counted.as_tuple().exponent < -3 or counted>Decimal("999999999999999.999"):
                raise StockError(f"CSV row {row_number} must have a non-negative count with at most three decimal places.")
            if not expected.is_finite() or expected<0 or expected.as_tuple().exponent < -3:
                raise StockError(f"CSV row {row_number} has an invalid expected quantity.")
            if baseline is not None and (not baseline.is_finite() or baseline<0 or baseline.as_tuple().exponent < -3):
                raise StockError(f"CSV row {row_number} has an invalid count-at-download value.")
            candidates.append((row_number,code,expected,baseline,counted))
            if len(candidates)>MAX_COUNT_ROWS:
                raise StockError(f"Import at most {MAX_COUNT_ROWS} counted rows in one worksheet.")
        if not candidates:
            raise StockError("Enter at least one physical count in the worksheet.")
    except UnicodeDecodeError as error:
        raise StockError("Stocktake worksheets must use UTF-8 encoding.") from error
    except csv.Error as error:
        raise StockError("The stocktake worksheet CSV is invalid or a field is too large.") from error

    codes={code for _,code,_,_,_ in candidates}
    product_by_code=dict(ProductCode.objects.filter(
        organization=organization,code__in=codes,product__organization=organization,product__is_archived=False,
    ).values_list("code","product_id"))
    result={}
    seen_products=set()
    lines_by_product={product_id:(line_id,expected,counted) for product_id,line_id,expected,counted in
        stocktake.lines.filter(product_id__in=set(product_by_code.values())).values_list("product_id","pk","expected_quantity","counted_quantity")}
    for row_number,code,expected,baseline,counted in candidates:
        product_id=product_by_code.get(code)
        if product_id is None:
            raise StockError(f"CSV row {row_number} uses a code that is not an active product in this workspace.")
        line_data=lines_by_product.get(product_id)
        if line_data is None:
            raise StockError(f"CSV row {row_number} refers to a product outside this stocktake.")
        line_id,expected_at_start,counted_at_export=line_data
        if expected_at_start!=expected:
            raise StockError(f"CSV row {row_number} expected quantity does not match this stocktake. Download the worksheet again.")
        if counted_at_export!=baseline:
            raise StockError(f"CSV row {row_number} has an older saved count. Download the worksheet again to avoid overwriting a newer count.")
        if product_id in seen_products:
            raise StockError(f"CSV row {row_number} repeats a product already included in the worksheet.")
        seen_products.add(product_id)
        result[line_id]=(counted,baseline,expected)
    return result


def record_stocktake_csv_counts(*,organization,actor,stocktake_id,content):
    if not Membership.objects.filter(organization=organization,user=actor,is_active=True,role__in=(Membership.Role.OWNER,Membership.Role.ADMIN,Membership.Role.MANAGER,Membership.Role.STAFF)).exists():
        raise StockError("An active stock operator membership is required.")
    stocktake=Stocktake.objects.filter(organization=organization,pk=stocktake_id).first()
    if stocktake is None:
        raise StockError("Stocktake is unavailable in this organization.")
    counts=parse_stocktake_worksheet(organization=organization,stocktake=stocktake,content=content)
    with transaction.atomic():
        locked=Stocktake.objects.select_for_update().filter(organization=organization,pk=stocktake_id).first()
        if locked is None or locked.status!=Stocktake.Status.OPEN:
            raise StockError("Only open stocktakes can import count worksheets.")
        # Do not lock joined Product rows here. Stock writes lock balances and
        # then insert movements whose FK checks need a key-share on Product;
        # locking Product before balance would invert that order and deadlock.
        lines=list(StocktakeLine.objects.select_for_update(of=("self",)).filter(stocktake=locked).select_related("product").order_by("product_id"))
        if any(line.product.is_archived for line in lines):
            raise StockError("A product changed after this stocktake started. Restart it before importing counts.")
        balances=list(StockBalance.objects.select_for_update().filter(
            organization=organization,location=locked.location,product_id__in=[line.product_id for line in lines],
        ).order_by("product_id"))
        current={balance.product_id:balance.on_hand for balance in balances}
        watermarks=dict(StockMovement.objects.filter(organization=organization,location=locked.location,
            product_id__in=[line.product_id for line in lines]).values("product_id").annotate(
                watermark=Max("pk")).values_list("product_id","watermark"))
        if len(current)!=len(lines) or any(
            watermarks.get(line.product_id,0)>line.movement_watermark
            or current.get(line.product_id)!=line.expected_quantity
            for line in lines
        ):
            raise StockError("Stock changed after this count began. Restart the stocktake before importing counts.")
        by_id={line.pk:line for line in lines}
        if not set(counts).issubset(by_id):
            raise StockError("One or more worksheet products do not belong to this stocktake.")
        for line_id,(quantity,baseline,expected) in counts.items():
            if by_id[line_id].counted_quantity!=baseline:
                raise StockError("A physical count changed after this worksheet was downloaded. Refresh the worksheet before importing.")
            if by_id[line_id].expected_quantity!=expected:
                raise StockError("Expected stock changed after this worksheet was downloaded. Refresh the worksheet before importing.")
            by_id[line_id].counted_quantity=quantity
        StocktakeLine.objects.bulk_update([by_id[line_id] for line_id in counts],("counted_quantity",))
    return len(counts)
