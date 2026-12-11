# VPS stage 80: offline acceptance and handoff

This is a checklist, not permission to activate a service or collect market data.
The existing `vps_preflight.py` and its checks remain unchanged.

## Calendar gate (pending authoritative evidence)

- Obtain a dated exchange notice covering the option contracts/venues actually
  collected, plus the official holiday calendar and later closures or schedule
  changes. Record issuer, URL, publication date, affected dates and hours.
- For 2026-11-28 through 2026-12-02, the ordinary Saturday–Wednesday pattern is
  only a research candidate. Do not treat equity market hours, general calendars,
  or expiry calendars as verified option sessions. Resolve holiday discrepancies
  and verify any exceptional closures first.
- The existing `shadow_schedule.load_calendar` accepts `source` and nonempty
  `sessions` (ISO dates mapped to Tehran-time intervals). It validates syntax,
  not official provenance, freshness or exchange closures. Never invent a session
  or use a fixture as the actual `sessions.json`.
- Keep the reviewed calendar outside Git, mode 0600. Do not publish or install a
  speculative calendar. A missing calendar is a real acceptance blocker.

### Evidence review for 21–25 Azar 1405

Reviewed on 12 December 2026 (Tehran). The paper-pilot calendar and the quote
source are pending verification.

| Item | Evidence reviewed | Evidence still needed |
| --- | --- | --- |
| Candidate dates | 21–25 Azar correspond to 12–16 December 2026, Saturday through Wednesday. The [calendar transcription](https://www.scribd.com/document/990789768/Calendar-1405) marks no public holiday on these dates. The [University of Tehran announcement](https://t.me/s/PRGeophysics?before=5052) points to the official PDF. | Check dated exchange notices for actual opening hours, exceptions and closures in the pilot window. Government office closures do not determine the exchange calendar, as shown by [the 18 Azar report](https://s4.soumashop.ir/news/7036941/). |
| TSE and IFB session hours | [Mehr's autumn review](https://s4.soumashop.ir/news/6971096/) describes a 09:00–12:30 Tehran regular session and a 12:30 close for the derivatives covered by the June change. [Saba Tamin's republication](https://t.me/sababrokerir/19202) references notice `180/140502403` dated 5 Khordad 1405. | Obtain the applicable dated TSE and IFB notices and the trading cutoff for each selected option series. |
| TSETMC quote provenance | [The REST release announcement reported by Tasnim](https://www.tasnimnews.ir/fa/news/1404/10/06/3481080/) points to [TSETMC's API guide](https://api.tsetmc.com/docs/), which returned HTTP 503 from the review environment. [Community endpoint notes](https://github.com/yghaderi/oxtapus/blob/master/docs/reference/tsetmc-endpoints.md) identify the option chain and order book as candidate data sources. | Get the provider's definition of the exchange timestamp, time zone, sequence or snapshot ordering, and bid/ask depth units. Compare a small sample of raw book records for the selected option and its underlying with the exchange contract notice. Capture local receipt time separately. |

After obtaining the exchange notices, compare the venue, instrument identifier,
contract multiplier and trading cutoff against the sample. Verify that the bid,
ask and both sizes share the documented quote time before mapping any field to
`quoted_at`. Keep this review out of `sessions.json` until the session evidence
has been verified.

## Initial configuration backup

Only for an observation-only configuration whose data root is **empty**, with
no service running. Execute as the intended user, not root. Create a separate
private backup destination (0700). Example on the prepared VPS:

```sh
umask 077
mkdir -m 700 -p "$HOME/.local/share/sherigit-pilot-backups"
python -B vps_stage80.py \
  --config-dir "$HOME/.config/sherigit-pilot" \
  --root "$HOME/.local/share/sherigit-pilot" \
  --destination "$HOME/.local/share/sherigit-pilot-backups"
```

The tool copies the two private configuration files and calendar if present,
records SHA-256 digests, recreates a separate empty root, and verifies a bytewise
restore in a temporary directory. It refuses symlinks, unsafe permissions,
nonempty roots and paper configurations. It never overwrites the live files,
starts a unit or accesses the network. The restore is a copy drill, not a
functional restoration of a deployed service. `calendar_present: false` means
that the backup is incomplete for real operation. A local backup on the same
VPS does not protect against disk/host loss; arrange a separate approved private
backup destination before live use. For a populated archive or SQLite ledger,
follow the coordinated procedure in `SHADOW_PILOT.md`, not this tool.

## Acceptance checklist (not yet passed)

- [ ] Official option session evidence reviewed and private calendar installed.
- [ ] Existing read-only preflight returns exit 0 and status `ok` for the actual
      config, unit and pinned dependencies; check unit syntax separately before
      any activation. The current unit draft is not installed.
- [ ] Full offline test suite passes; no removed tests, unexpected network
      attempts or production data changes. Both existing CI matrix jobs pass.
- [ ] Private backup and isolated restore drill pass on the VPS; independent
      backup and operational recovery scope reviewed before live data use.
- [ ] Owner reviews evidence and accepts the 80% milestone. No service or market
      request may be enabled by this checklist; that requires separate approval.
