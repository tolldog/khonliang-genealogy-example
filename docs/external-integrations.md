# External research integrations

Ancestry remains the master tree. Re-import GEDCOM exports and use external results as research leads, not as confirmed identities or relationships. Apply tree corrections manually in Ancestry.

| System | Access | Terms and constraints | What we do |
| --- | --- | --- | --- |
| Ancestry | Manually exported GEDCOM | [Terms §1.3](https://www.ancestry.com/c/legal/termsandconditions) restrict automated access | Link only: turn citation `_APID` values into record links. |
| FamilySearch | Browser links | [API app approval](https://developers.familysearch.org/main/docs/app-approval-considerations) is required; historical-record access is restricted | Link only: open a supplied ARK manually. No unofficial API. |
| Find a Grave | Browser links | Covered by the [Ancestry terms](https://www.ancestry.com/c/legal/termsandconditions) | Link only: find memorial URLs in notes and citation pages the user already has. |
| WikiTree | [Public read-only API](https://github.com/wikitree/wikitree-api) | Public profiles only, respect privacy limits and identify the app with `appId` | Look up profiles, search for candidates, and compare names and years. |
| Chronicling America | [Public loc.gov JSON API](https://www.loc.gov/apis/additional-apis/chronicling-america-api/) | [20 requests per minute](https://www.loc.gov/apis/json-and-yaml/working-within-limits/); an hour-long block if exceeded | Search newspapers by quoted name, optional locality and year range. |
| NARA Catalog | [Read-only Catalog API v2](https://www.archives.gov/research/catalog/help/api) | Key required; no bulk harvesting, caching or storing returned content; attribution required | Search for transient catalog leads. Manually verify a lead before saving a citation. |

**Never scrape Ancestry, Find a Grave, or FamilySearch records.** Building a link does not fetch or verify its target. A browser may require sign-in, a subscription, or access rights to open the link.

## Deep links

| Entity | URL |
| --- | --- |
| Ancestry record (`_APID` is `dbid::recordid`, optionally prefixed with `1,` or another numeric version) | `https://www.ancestry.com/discoveryui-content/view/{recordid}:{dbid}` |
| FamilySearch tree person | `https://www.familysearch.org/ark:/61903/4:1:{ID}` |
| FamilySearch record persona | `https://www.familysearch.org/ark:/61903/1:1:{ID}` |
| FamilySearch record | `https://www.familysearch.org/ark:/61903/1:2:{ID}` |
| FamilySearch image | `https://www.familysearch.org/ark:/61903/3:1:{ID}` |
| Find a Grave memorial | `https://www.findagrave.com/memorial/{id}` |
| WikiTree profile | `https://www.wikitree.com/wiki/{WikiTreeID}` |
| Chronicling America newspaper item | Use the item URL returned by loc.gov. |
| NARA Catalog record | `https://catalog.archives.gov/id/{NAID}` |

## Rate limits and credentials

- **WikiTree:** one request per second per public API client, with `appId=khonliang-genealogy`. No login credentials are needed for public profiles.
- **Chronicling America:** one request every 3.5 seconds per client. On HTTP 429, wait an hour before another network request. If the site shows a CAPTCHA, stop and wait an hour as well; do not automate around it. No credentials required.
- **NARA:** request a read-only key from NARA and provide it via the `NARA_API_KEY` environment variable. The default NARA quota is 10,000 queries per month per key. Never commit the key or put it in command arguments or query strings. NARA responses are not cached; keep API hits transient and save only manually verified citation pointers, not returned API content.

Reuse a client to preserve its rate limit state. On HTTP 429, the client reports how long to wait and does not retry automatically. When running multiple clients or processes, budget requests across them against the service's shared limit.

> This product uses the National Archives Catalog API but is not endorsed or certified by the National Archives and Records Administration.
