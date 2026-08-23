# OWMEN Spoofer v4.3

Kernel-level HWID spoofer for FiveM. Intercepts hardware reads at ring-0.

## Plug & Play — No compile needed

Every push to `main` triggers GitHub Actions to auto-build `owmen_filter.sys`
and package a ready-to-run zip under **Releases**.

**Just download the latest release zip and follow README.txt inside.**

## Repo structure

```
driver/
  owmen_filter_v41.cpp   Kernel driver source (WDM, x64)
spoofer/
  owmen_spoofer_v43.py   Python spoofer (hang-proof, progress bar + dialog)
.github/workflows/
  build.yml              Auto-build + sign + release pipeline
```

## What gets spoofed

| Field | Method |
|---|---|
| Disk serial | IOCTL_STORAGE_QUERY_PROPERTY intercept (kernel) |
| Motherboard / SMBIOS | GetSystemFirmwareTable RSMB blob patch (kernel) |
| TPM EK hash | TBS IOCTL dispatch hook (kernel) |
| MAC address | Registry + NIC cycle |
| Volume serials | NTFS boot sector write |
| GPU PnP | DeviceDesc registry patch |
| MachineGuid / HwProfileGuid | Registry |
| DigitalProductId | Registry binary patch |
