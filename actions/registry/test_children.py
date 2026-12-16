"""The ids of every child Famly flags as a test child. READ-ONLY, the INTERNAL API (the public one has no such flag).

Strict: a child without a true/false flag, or a list that does not end, raises, because the refresh deletes the
registry rows of the ids returned here.
"""

from actions.adhoc_dates.runner import LIST_QUERY, MAX_PAGES, STATUSES
from actions.adhoc_requests import reads


def read(gql, sites=None) -> set[str]:
    sites = reads.sites() if sites is None else sites
    if not sites:
        raise reads.IncompleteRead("no nursery in the catalogue")
    found = set()
    for _, site_id in sites:
        cursor, seen = None, 0
        for _ in range(MAX_PAGES):
            body = gql.execute(query_path=LIST_QUERY, operation_name="AdhocDatesChildrenList", variables={
                "siteId": site_id, "filter": {"enrollmentStatuses": STATUSES}, "limit": 100, "cursor": cursor})
            page = body["data"]["childrenList"]
            seen += len(page["children"])
            for child in page["children"]:
                if not isinstance(child["isTestChild"], bool):
                    raise reads.IncompleteRead("a child without a test flag")
                if child["isTestChild"]:
                    found.add(child["id"])
            last, cursor = cursor, page["next"]
            if not cursor:
                if not seen:
                    raise reads.IncompleteRead("a nursery with no children")
                break
            if cursor == last:
                raise reads.IncompleteRead("the cursor did not move")
        else:
            raise reads.IncompleteRead("too many pages of children")
    return found
