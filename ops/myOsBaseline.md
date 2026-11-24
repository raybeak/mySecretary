# ~/myOs Baseline Integration Notes (Laptop)

- **Network Isolation**: `mySecretarySpoke.service` binds strictly to `tailscale0` (`100.64.0.0/10`) on TCP `8765`. Never open `8765` on `ufw` public/LAN interfaces; allow `in on tailscale0 to any port 8765 proto tcp` only if explicit interface rules are enforced.
- **Zero-Disk Secrets**: Both `mySecretaryHub.service` and `mySecretarySpoke.service` inject environment secrets in memory via `envrun` (`~/workspace/.env.gpg`). Never create `.env` files inside `~/workspace/mySecretary`.
- **myosSweeper Alignment**: Register `mySecretaryHub.service` and `mySecretarySpoke.service` in `~/myOs/servicesV2.txt` before enabling permanently so `myosSweeper` HIDS treats them as expected user units.
- **Resource Envelope**: `MemoryMax=250M` (Hub) and `MemoryMax=64M` (Spoke) protect the `7.0 GiB` Laptop RAM ceiling.
