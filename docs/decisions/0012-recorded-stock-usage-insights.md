# Decision 0012: Show recorded stock usage beside current stock

The product already had operational activity summaries and rule-based replenishment suggestions. Those views answer what happened in aggregate and which configured rule needs attention, but do not put a product/location's recent recorded issues next to its current on-hand amount for routine review.

Add a read-only stock insight page that shows the last 30 days of ledger movements explicitly recorded as issues, average issued quantity per day, current on-hand quantity, and any enabled reorder point for that product/location. Rows are tenant scoped, active product/location scoped, database aggregated, and paginated in groups of 50.

This is a deterministic historical summary, not a demand forecast. It excludes receipts, transfers, adjustments and sales not recorded as issue movements. A zero issue total does not establish that there was no demand. The feature does not infer lead times, safety stock, monetary valuation, or create purchase orders. Existing replenishment rules remain the source for actionable suggestions.

The report is available to active workspace members and is read-only. The page is paginated and the full CSV export streams tenant-scoped rows; both use the same measure and explicitly label the 30-day historical window. CSV text labels are formula guarded and the response is marked private/no-store. It adds no dependency or schema change. Its 30-day window is fixed for a simple consistent first implementation.
