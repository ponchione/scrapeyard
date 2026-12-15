# Technical debt closeout

All code and CI items from the technical-debt backlog are resolved. Delete this
file (`git rm TECH_DEBT.md`) once the two remaining operator checks below are
complete.

- The permanent consumer contract and verification commands live in
  [docs/EYEBOX_CONTRACT.md](docs/EYEBOX_CONTRACT.md).
- Production release and operational records live in
  [CHANGELOG.md](CHANGELOG.md), [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md), and
  [docs/MONITORING.md](docs/MONITORING.md).

## Remaining operator checks (production host / R2)

- **TD-19 (ingress expiry tracking):** Confirm Eyebox **production's**
  Cloudflare Access service token expiry is listed in
  `/etc/systemd/system/scrapeyard-health.service.d/edge.conf` (`--expires`),
  update [docs/MONITORING.md](docs/MONITORING.md#on-the-first-production-host)
  if separate from staging, and clean the two remaining reverse-proxy lines in
  `../eyebox/docs/deployment-topology.md`.
- **TD-21 (recovery material & R2 headroom):** Refresh `deploy.env.age` from
  the current `/etc/scrapeyard/deploy.env` and store a second copy
  off-workstation (NordPass or SOPS in `../eyebox/recovery/`), and prune
  unlocked (>35 days old) superseded releases from R2 `releases/` (keeping the
  running release `c5d1ae0` and rollback `3c076c0`) to stay inside the 10 GB
  free tier.
