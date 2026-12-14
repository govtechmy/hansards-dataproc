"""Shared author-history validation and record resolution."""

# Start dates are required by the DB. Preserve unsubstantiated records and their
# IDs, but never let their unverified dates authorize an identity assignment.
UNVERIFIED_DERIVED = 'unverified_derived_years_mentioned'


def resolve_author_history_ids(cursor, author_ids, day, *, house=None):
    """Prefer date-covering history; allow PRU-backed derived placeholders.

    An out-of-range inferred record can identify its author when official PRU
    membership independently covers the speech. Never extend a precise role or
    use an unverified record. No history IDs or dates are created/modified here.
    """
    if not author_ids:
        return {}
    allow_pru = house in {0, 2, 'DR', 'KK', 'dr', 'kk', 'dewan-rakyat', 'kamar-khas'}
    dates = 'ah.start_date <= %s AND (ah.end_date >= %s OR ah.end_date IS NULL)'
    eligibility = dates
    params = [list(author_ids), UNVERIFIED_DERIVED, day, day]
    if allow_pru:
        eligibility += """ OR (
            ah.exec_posts = %s AND EXISTS (
                SELECT 1 FROM api_author_history_parliament p
                JOIN api_parliamentary_cycle c ON c.term=p.term AND c.house=0
                WHERE p.author_id=ah.author_id AND c.start_date <= %s AND c.end_date >= %s
            ))"""
        params.extend(['derived_years_mentioned', day, day])
    rank = ''
    if allow_pru:
        rank = f'CASE WHEN {dates} THEN 0 ELSE 1 END,'
        params.extend([day, day])
    cursor.execute(f"""
        SELECT ah.record_id, a.new_author_id
        FROM api_author_history ah
        JOIN api_author a ON a.new_author_id = ah.author_id
        WHERE a.new_author_id = ANY(%s)
        AND ah.exec_posts IS DISTINCT FROM %s
        AND ({eligibility})
        ORDER BY a.new_author_id,
        {rank}
        CASE WHEN ah.exec_posts = 'derived_years_mentioned' THEN 1 ELSE 0 END,
        CASE WHEN NULLIF(btrim(ah.exec_posts), '') IS NOT NULL
                  AND ah.exec_posts <> 'derived_years_mentioned' THEN 0 ELSE 1 END,
        ah.start_date DESC, ah.record_id ASC
        """, tuple(params))
    result = {}
    for row in cursor.fetchall():
        if isinstance(row, dict):
            record_id, author_id = row['record_id'], row['new_author_id']
        else:
            record_id, author_id = row
        result.setdefault(author_id, record_id)
    return result
