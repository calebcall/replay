"""Read a single page of request activity without loading every job into memory."""

from urllib.parse import urlencode

import manager

PAGE_SIZE = 10
VIEWS = ("acquisitions", "deletions", "missing")


def page(db, report, args, now, cfg):
    summary = db.execute(
        """SELECT
        count(*) FILTER (WHERE s.job IS NULL OR s.request_id=j.id) AS lifetime,
        count(*) FILTER (WHERE created >= ? AND (s.job IS NULL OR s.request_id=j.id)) AS today,
        count(*) FILTER (WHERE state IN ('Pending', 'Submitted', 'Awaiting approval',
            'Approved', 'Processing', 'Partially available')) AS pending,
        count(*) FILTER (WHERE state IN ('Failed', 'Request failed')) AS failed,
        count(*) FILTER (WHERE state IN ('Review', 'Check Seerr')) AS review,
        count(*) FILTER (WHERE state != 'Removed') AS acquisitions,
        count(*) FILTER (WHERE state = 'Removed') AS deletions,
        count(*) FILTER (WHERE reason = 'Would remove') AS candidates,
        coalesce(sum(size), 0) AS used FROM jobs j LEFT JOIN season_jobs s ON s.job=j.id""",
        (manager.day_start(now, cfg),),
    ).fetchone()
    proposals = report.get("proposals", [])
    counts = dict(
        acquisitions=summary["acquisitions"],
        deletions=summary["deletions"],
        missing=len(proposals),
    )
    view = args.get("view")
    if view not in VIEWS:
        view = "missing" if not counts["acquisitions"] and proposals else "acquisitions"
    query = args.get("q", "").strip()
    number = max(1, args.get("page", 1, type=int))
    jobs = []
    if view == "missing":
        matches = [
            j
            for j in proposals
            if query.casefold() in (j["title"] + " " + j["provider"]).casefold()
        ]
        total = len(matches)
    else:
        where = (
            " WHERE j.state " + ("=" if view == "deletions" else "!=") + " 'Removed'"
        )
        params = []
        if query:
            where += " AND instr(lower(coalesce(j.title,'') || ' ' || j.provider || ' ' || j.state || ' ' || coalesce(j.reason,'')),lower(?)) > 0"
            params.append(query)
        total = db.execute("SELECT count(*) FROM jobs j" + where, params).fetchone()[0]
    pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    number = min(number, pages)
    offset = (number - 1) * PAGE_SIZE
    if view == "missing":
        visible = matches[offset : offset + PAGE_SIZE]
    else:
        visible = []
        order = "d.removed_at DESC, j.id DESC" if view == "deletions" else "j.id DESC"
        sql = manager.HISTORY + where + " ORDER BY " + order + " LIMIT ? OFFSET ?"
        jobs = [dict(row) for row in db.execute(sql, (*params, PAGE_SIZE, offset))]

    def link(n):
        return "?" + urlencode(dict(view=view, q=query, page=n))

    return dict(
        view=view,
        counts=counts,
        query=query,
        jobs=jobs,
        visible=visible,
        stats=summary,
        total=total,
        first=offset + 1 if total else 0,
        last=min(offset + PAGE_SIZE, total),
        number=number,
        pages=pages,
        link=link,
    )
