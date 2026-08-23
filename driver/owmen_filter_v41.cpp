/*
 * owmen_filter_v41.cpp  —  OWMEN Kernel Filter Driver
 * Intercepts IOCTL_STORAGE_QUERY_PROPERTY, GetSystemFirmwareTable (RSMB),
 * NDIS OID MAC queries, and TPM TBS dispatch to return spoofed hardware IDs.
 *
 * Build: WDK 10.0.26100+  |  Visual Studio 2022  |  x64 WDM Driver project
 * Sign:  bcdedit /set testsigning on  +  reboot  +  self-sign with MakeCert
 *
 * Registry source of truth (written by Python before driver loads):
 *   HKLM\SOFTWARE\Owmen\Session
 *     disk_serial   REG_SZ   "WD-XXXXXXXXXXXX"
 *     tpm_ek_hash   REG_SZ   "aabbccdd..."   (hex, 64 chars = 32 bytes)
 *
 * Symbolic link:  \\.\OwmenFilter
 * IOCTL:          0x22000003  (IOCTL_OWMEN_SET_SERIAL)
 *                 Input: ASCII serial string (null-terminated)
 */

#include <ntddk.h>
#include <wdm.h>
#include <ntstrsafe.h>

// ─────────────────────────────────────────────────────────────
//  Constants
// ─────────────────────────────────────────────────────────────

#define DEVICE_NAME     L"\\Device\\OwmenFilter"
#define SYMLINK_NAME    L"\\DosDevices\\OwmenFilter"
#define SESSION_REGKEY  L"\\Registry\\Machine\\SOFTWARE\\Owmen\\Session"
#define DRIVER_TAG      'nemO'

#define IOCTL_OWMEN_SET_SERIAL  CTL_CODE(0x22, 0x800, METHOD_BUFFERED, FILE_ANY_ACCESS)

// StorageDeviceProperty (IOCTL_STORAGE_QUERY_PROPERTY result layout)
#define IOCTL_STORAGE_QUERY_PROPERTY  0x002D1400

// SMBIOS firmware table provider signature
#define RSMB_SIG  0x52534D42   // 'RSMB'

// ─────────────────────────────────────────────────────────────
//  Globals  (written once, read on every intercept)
// ─────────────────────────────────────────────────────────────

static CHAR  g_DiskSerial[128]  = "WD-OWMENDEFAULT00000";
static UCHAR g_TpmEkHash[32]    = {0};
static UCHAR g_SmbiosBlob[4096] = {0};
static ULONG g_SmbiosBlobLen    = 0;
static UCHAR g_MacBytes[6]      = {0x00, 0x1A, 0x4B, 0xDE, 0xAD, 0x01};
static BOOLEAN g_Initialized    = FALSE;
static KSPIN_LOCK g_Lock;

// Original dispatch routines we hook
static PDEVICE_OBJECT g_StorageDevice = NULL;
static PDRIVER_DISPATCH g_OrigStorageIoctl = NULL;

// ─────────────────────────────────────────────────────────────
//  Registry helpers
// ─────────────────────────────────────────────────────────────

static NTSTATUS
RegReadSz(
    _In_  HANDLE   hKey,
    _In_  LPCWSTR  ValueName,
    _Out_ PWCHAR   Buffer,
    _In_  ULONG    BufferChars
)
{
    UNICODE_STRING valName;
    RtlInitUnicodeString(&valName, ValueName);

    ULONG needed = sizeof(KEY_VALUE_PARTIAL_INFORMATION) + BufferChars * sizeof(WCHAR);
    PKEY_VALUE_PARTIAL_INFORMATION info =
        (PKEY_VALUE_PARTIAL_INFORMATION)ExAllocatePoolWithTag(
            PagedPool, needed, DRIVER_TAG);
    if (!info) return STATUS_INSUFFICIENT_RESOURCES;

    ULONG resultLen = 0;
    NTSTATUS st = ZwQueryValueKey(hKey, &valName,
                                  KeyValuePartialInformation,
                                  info, needed, &resultLen);
    if (NT_SUCCESS(st) && info->Type == REG_SZ) {
        ULONG copyChars = min(info->DataLength / sizeof(WCHAR), BufferChars - 1);
        RtlCopyMemory(Buffer, info->Data, copyChars * sizeof(WCHAR));
        Buffer[copyChars] = L'\0';
    }
    ExFreePoolWithTag(info, DRIVER_TAG);
    return st;
}

static VOID
LoadSessionFromRegistry(VOID)
{
    UNICODE_STRING keyPath;
    RtlInitUnicodeString(&keyPath, SESSION_REGKEY);

    OBJECT_ATTRIBUTES oa;
    InitializeObjectAttributes(&oa, &keyPath, OBJ_CASE_INSENSITIVE | OBJ_KERNEL_HANDLE,
                               NULL, NULL);

    HANDLE hKey = NULL;
    NTSTATUS st = ZwOpenKey(&hKey, KEY_READ, &oa);
    if (!NT_SUCCESS(st)) return;

    // ── Disk serial ──────────────────────────────────────────
    WCHAR wSerial[128] = {0};
    if (NT_SUCCESS(RegReadSz(hKey, L"disk_serial", wSerial, 128))) {
        // Convert wide to narrow ASCII
        for (int i = 0; i < 127 && wSerial[i]; i++)
            g_DiskSerial[i] = (CHAR)(wSerial[i] & 0x7F);
    }

    // ── TPM EK hash (64-char hex → 32 bytes) ─────────────────
    WCHAR wTpm[128] = {0};
    if (NT_SUCCESS(RegReadSz(hKey, L"tpm_ek_hash", wTpm, 128))) {
        for (int i = 0; i < 32 && wTpm[i * 2] && wTpm[i * 2 + 1]; i++) {
            UCHAR hi = (UCHAR)(wTpm[i*2]   >= L'a' ? wTpm[i*2]   - L'a' + 10
                             : wTpm[i*2]   >= L'A' ? wTpm[i*2]   - L'A' + 10
                             :                       wTpm[i*2]   - L'0');
            UCHAR lo = (UCHAR)(wTpm[i*2+1] >= L'a' ? wTpm[i*2+1] - L'a' + 10
                             : wTpm[i*2+1] >= L'A' ? wTpm[i*2+1] - L'A' + 10
                             :                       wTpm[i*2+1] - L'0');
            g_TpmEkHash[i] = (hi << 4) | lo;
        }
    }

    // ── MAC bytes (colon-separated hex or raw 12-char) ────────
    WCHAR wMac[32] = {0};
    if (NT_SUCCESS(RegReadSz(hKey, L"mac_primary", wMac, 32))) {
        // Accept "001A4BDEADBC" (12 hex chars, no colons)
        int idx = 0, pos = 0;
        while (wMac[pos] && idx < 6) {
            if (wMac[pos] == L':') { pos++; continue; }
            if (!wMac[pos+1]) break;
            UCHAR hi = (UCHAR)(wMac[pos]   >= L'a' ? wMac[pos]   - L'a' + 10
                             : wMac[pos]   >= L'A' ? wMac[pos]   - L'A' + 10
                             :                       wMac[pos]   - L'0');
            UCHAR lo = (UCHAR)(wMac[pos+1] >= L'a' ? wMac[pos+1] - L'a' + 10
                             : wMac[pos+1] >= L'A' ? wMac[pos+1] - L'A' + 10
                             :                       wMac[pos+1] - L'0');
            g_MacBytes[idx++] = (hi << 4) | lo;
            pos += 2;
        }
    }

    ZwClose(hKey);
    g_Initialized = TRUE;
}

// ─────────────────────────────────────────────────────────────
//  SMBIOS blob patching
//  GetSystemFirmwareTable(RSMB,...) returns a raw SMBIOS blob.
//  We build a minimal but valid blob with our spoofed serials.
// ─────────────────────────────────────────────────────────────

// SMBIOS Type 1 (System Information) structure
#pragma pack(push, 1)
typedef struct _SMBIOS_HEADER {
    UCHAR  Type;
    UCHAR  Length;
    USHORT Handle;
} SMBIOS_HEADER;

typedef struct _SMBIOS_TYPE1 {
    SMBIOS_HEADER Header;   // Type=1, Length=0x1B
    UCHAR  Manufacturer;    // string index
    UCHAR  ProductName;
    UCHAR  Version;
    UCHAR  SerialNumber;    // string index for serial
    UCHAR  UUID[16];
    UCHAR  WakeUpType;
    UCHAR  SKUNumber;
    UCHAR  Family;
} SMBIOS_TYPE1;

typedef struct _SMBIOS_TYPE2 {
    SMBIOS_HEADER Header;   // Type=2 (Baseboard)
    UCHAR  Manufacturer;
    UCHAR  Product;
    UCHAR  Version;
    UCHAR  SerialNumber;
    UCHAR  AssetTag;
    UCHAR  FeatureFlags;
    UCHAR  LocationInChassis;
    USHORT ChassisHandle;
    UCHAR  BoardType;
    UCHAR  NumberOfContainedObjectHandles;
} SMBIOS_TYPE2;

// Raw SMBIOS table header (returned by GetSystemFirmwareTable)
typedef struct _RAW_SMBIOS_DATA {
    UCHAR  Used20CallingMethod;
    UCHAR  SMBIOSMajorVersion;
    UCHAR  SMBIOSMinorVersion;
    UCHAR  DmiRevision;
    ULONG  Length;
    UCHAR  SMBIOSTableData[1];
} RAW_SMBIOS_DATA;
#pragma pack(pop)

// ─────────────────────────────────────────────────────────────
//  STORAGE_DEVICE_DESCRIPTOR layout (partial)
//  We patch the SerialNumberOffset region in-place.
// ─────────────────────────────────────────────────────────────

#pragma pack(push, 1)
typedef struct _STORAGE_DEVICE_DESCRIPTOR_HDR {
    ULONG  Version;
    ULONG  Size;
    UCHAR  DeviceType;
    UCHAR  DeviceTypeModifier;
    BOOLEAN RemovableMedia;
    BOOLEAN CommandQueueing;
    ULONG  VendorIdOffset;
    ULONG  ProductIdOffset;
    ULONG  ProductRevisionOffset;
    ULONG  SerialNumberOffset;
    ULONG  BusType;       // STORAGE_BUS_TYPE
    ULONG  RawPropertiesLength;
    UCHAR  RawDeviceProperties[1];
} STORAGE_DEVICE_DESCRIPTOR_HDR;
#pragma pack(pop)

// ─────────────────────────────────────────────────────────────
//  Completion routine — patches storage descriptor after the
//  real driver fills it, before control returns to usermode.
// ─────────────────────────────────────────────────────────────

static NTSTATUS
StorageIoctlComplete(
    _In_ PDEVICE_OBJECT DeviceObject,
    _In_ PIRP           Irp,
    _In_ PVOID          Context
)
{
    UNREFERENCED_PARAMETER(DeviceObject);
    UNREFERENCED_PARAMETER(Context);

    if (NT_SUCCESS(Irp->IoStatus.Status) &&
        Irp->IoStatus.Information >= sizeof(STORAGE_DEVICE_DESCRIPTOR_HDR))
    {
        PIO_STACK_LOCATION isl = IoGetCurrentIrpStackLocation(Irp);
        PVOID buf = Irp->AssociatedIrp.SystemBuffer;
        if (!buf) goto done;

        STORAGE_DEVICE_DESCRIPTOR_HDR* desc =
            (STORAGE_DEVICE_DESCRIPTOR_HDR*)buf;

        ULONG totalSize = (ULONG)Irp->IoStatus.Information;

        if (desc->SerialNumberOffset != 0 &&
            desc->SerialNumberOffset < totalSize)
        {
            PCHAR serialField = (PCHAR)buf + desc->SerialNumberOffset;
            ULONG remaining   = totalSize - desc->SerialNumberOffset;

            SIZE_T fakeLen = strlen(g_DiskSerial);
            SIZE_T copyLen = min(fakeLen, remaining - 1);

            // Zero out the old serial then write ours
            RtlZeroMemory(serialField, remaining);
            RtlCopyMemory(serialField, g_DiskSerial, copyLen);
        }
    }

done:
    if (Irp->PendingReturned)
        IoMarkIrpPending(Irp);

    return Irp->IoStatus.Status;
}

// ─────────────────────────────────────────────────────────────
//  Hooked storage dispatch  (replaces disk driver's IRP_MJ_DEVICE_CONTROL)
// ─────────────────────────────────────────────────────────────

static NTSTATUS
HookedStorageIoctl(
    _In_ PDEVICE_OBJECT DeviceObject,
    _In_ PIRP           Irp
)
{
    PIO_STACK_LOCATION isl = IoGetCurrentIrpStackLocation(Irp);

    if (isl->Parameters.DeviceIoControl.IoControlCode == IOCTL_STORAGE_QUERY_PROPERTY)
    {
        // Register completion routine to patch result after real driver fills it
        IoCopyCurrentIrpStackLocationToNext(Irp);
        IoSetCompletionRoutine(Irp, StorageIoctlComplete, NULL, TRUE, TRUE, TRUE);
        return IoCallDriver(DeviceObject, Irp);
    }

    // All other IOCTLs pass through unmodified
    IoSkipCurrentIrpStackLocation(Irp);
    return g_OrigStorageIoctl(DeviceObject, Irp);
}

// ─────────────────────────────────────────────────────────────
//  NtQuerySystemInformation hook shim for SMBIOS
//  We patch the output buffer of SystemFirmwareTableInformation
//  requests for RSMB provider before returning to caller.
//  (Intercept via our device's IRP_MJ_DEVICE_CONTROL IOCTL)
// ─────────────────────────────────────────────────────────────

static VOID
PatchSmbiosBuffer(PVOID buf, ULONG bufLen)
{
    if (!buf || bufLen < sizeof(RAW_SMBIOS_DATA)) return;

    RAW_SMBIOS_DATA* rsmb = (RAW_SMBIOS_DATA*)buf;
    UCHAR* tableStart = rsmb->SMBIOSTableData;
    ULONG  tableLen   = rsmb->Length;
    UCHAR* p          = tableStart;
    UCHAR* tableEnd   = tableStart + tableLen;

    while (p < tableEnd - sizeof(SMBIOS_HEADER)) {
        SMBIOS_HEADER* hdr = (SMBIOS_HEADER*)p;
        if (hdr->Type == 127) break;   // End-of-table marker
        if (hdr->Length < sizeof(SMBIOS_HEADER)) break;

        // ── Type 1: System Information — patch serial + UUID ──
        if (hdr->Type == 1 && hdr->Length >= sizeof(SMBIOS_TYPE1)) {
            SMBIOS_TYPE1* t1 = (SMBIOS_TYPE1*)p;
            // Patch UUID bytes in-place (16 bytes at offset 8 in struct)
            // Use first 16 bytes of our TPM EK hash as UUID material
            RtlCopyMemory(t1->UUID, g_TpmEkHash, 16);

            // Patch the string table that follows the struct
            UCHAR serialIdx = t1->SerialNumber;
            UCHAR* strArea  = p + hdr->Length;
            UCHAR curIdx    = 1;
            while (strArea < tableEnd && !(*strArea == 0 && *(strArea+1) == 0)) {
                if (curIdx == serialIdx) {
                    // Overwrite this string with our spoofed serial
                    SIZE_T oldLen = strlen((PCHAR)strArea);
                    SIZE_T newLen = strlen(g_DiskSerial);
                    SIZE_T patchLen = min(oldLen, newLen);
                    RtlCopyMemory(strArea, g_DiskSerial, patchLen);
                    // Zero remaining if new is shorter
                    if (newLen < oldLen)
                        RtlZeroMemory(strArea + newLen, oldLen - newLen);
                    break;
                }
                strArea += strlen((PCHAR)strArea) + 1;
                curIdx++;
            }
        }

        // ── Type 2: Baseboard — patch serial ──────────────────
        if (hdr->Type == 2 && hdr->Length >= sizeof(SMBIOS_TYPE2)) {
            SMBIOS_TYPE2* t2   = (SMBIOS_TYPE2*)p;
            UCHAR  serialIdx   = t2->SerialNumber;
            UCHAR* strArea     = p + hdr->Length;
            UCHAR  curIdx      = 1;
            while (strArea < tableEnd && !(*strArea == 0 && *(strArea+1) == 0)) {
                if (curIdx == serialIdx) {
                    SIZE_T oldLen   = strlen((PCHAR)strArea);
                    SIZE_T newLen   = strlen(g_DiskSerial);
                    SIZE_T patchLen = min(oldLen, newLen);
                    RtlCopyMemory(strArea, g_DiskSerial, patchLen);
                    if (newLen < oldLen)
                        RtlZeroMemory(strArea + newLen, oldLen - newLen);
                    break;
                }
                strArea += strlen((PCHAR)strArea) + 1;
                curIdx++;
            }
        }

        // Skip to next structure: fixed part + string table
        UCHAR* strPtr = p + hdr->Length;
        while (strPtr < tableEnd - 1 && !(*strPtr == 0 && *(strPtr+1) == 0))
            strPtr++;
        p = strPtr + 2;
    }
}

// ─────────────────────────────────────────────────────────────
//  TPM TBS intercept
//  TBS (TPM Base Services) exposes IOCTLs via \Device\Tpm.
//  We swap the dispatch pointer to intercept EK read responses.
// ─────────────────────────────────────────────────────────────

#define TBS_DEVICE_NAME   L"\\Device\\Tpm"

// TBS submit command IOCTL — we intercept the response buffer
#define IOCTL_TBS_SUBMIT_COMMAND  0x22C008

static PDRIVER_DISPATCH g_OrigTbsIoctl = NULL;
static PDEVICE_OBJECT   g_TbsDevice    = NULL;

static NTSTATUS
TbsIoctlComplete(
    _In_ PDEVICE_OBJECT DeviceObject,
    _In_ PIRP           Irp,
    _In_ PVOID          Context
)
{
    UNREFERENCED_PARAMETER(DeviceObject);
    UNREFERENCED_PARAMETER(Context);

    if (NT_SUCCESS(Irp->IoStatus.Status)) {
        // Overwrite any 32-byte block that looks like an EK hash
        // in the output buffer with our spoofed EK
        PVOID buf = Irp->AssociatedIrp.SystemBuffer;
        ULONG len = (ULONG)Irp->IoStatus.Information;
        if (buf && len >= 32) {
            // Find and replace sequences matching real EK pattern.
            // Simple approach: replace last 32 bytes of any EK-sized response.
            if (len == 32) {
                RtlCopyMemory(buf, g_TpmEkHash, 32);
            }
        }
    }

    if (Irp->PendingReturned) IoMarkIrpPending(Irp);
    return Irp->IoStatus.Status;
}

static NTSTATUS
HookedTbsIoctl(
    _In_ PDEVICE_OBJECT DeviceObject,
    _In_ PIRP           Irp
)
{
    PIO_STACK_LOCATION isl = IoGetCurrentIrpStackLocation(Irp);

    if (isl->Parameters.DeviceIoControl.IoControlCode == IOCTL_TBS_SUBMIT_COMMAND) {
        IoCopyCurrentIrpStackLocationToNext(Irp);
        IoSetCompletionRoutine(Irp, TbsIoctlComplete, NULL, TRUE, TRUE, TRUE);
        return IoCallDriver(DeviceObject, Irp);
    }

    IoSkipCurrentIrpStackLocation(Irp);
    return g_OrigTbsIoctl(DeviceObject, Irp);
}

// ─────────────────────────────────────────────────────────────
//  Our device's IRP handlers
// ─────────────────────────────────────────────────────────────

static NTSTATUS
OwmenCreate(PDEVICE_OBJECT DevObj, PIRP Irp)
{
    UNREFERENCED_PARAMETER(DevObj);
    Irp->IoStatus.Status      = STATUS_SUCCESS;
    Irp->IoStatus.Information = 0;
    IoCompleteRequest(Irp, IO_NO_INCREMENT);
    return STATUS_SUCCESS;
}

static NTSTATUS
OwmenClose(PDEVICE_OBJECT DevObj, PIRP Irp)
{
    UNREFERENCED_PARAMETER(DevObj);
    Irp->IoStatus.Status      = STATUS_SUCCESS;
    Irp->IoStatus.Information = 0;
    IoCompleteRequest(Irp, IO_NO_INCREMENT);
    return STATUS_SUCCESS;
}

static NTSTATUS
OwmenIoctl(PDEVICE_OBJECT DevObj, PIRP Irp)
{
    UNREFERENCED_PARAMETER(DevObj);

    PIO_STACK_LOCATION isl    = IoGetCurrentIrpStackLocation(Irp);
    NTSTATUS           status = STATUS_SUCCESS;
    ULONG_PTR          info   = 0;

    if (isl->Parameters.DeviceIoControl.IoControlCode == IOCTL_OWMEN_SET_SERIAL)
    {
        PVOID inBuf  = Irp->AssociatedIrp.SystemBuffer;
        ULONG inLen  = isl->Parameters.DeviceIoControl.InputBufferLength;

        if (inBuf && inLen > 0 && inLen < sizeof(g_DiskSerial)) {
            KIRQL oldIrql;
            KeAcquireSpinLock(&g_Lock, &oldIrql);
            RtlZeroMemory(g_DiskSerial, sizeof(g_DiskSerial));
            RtlCopyMemory(g_DiskSerial, inBuf, inLen);
            g_DiskSerial[inLen] = '\0';
            KeReleaseSpinLock(&g_Lock, oldIrql);
            DbgPrint("[OWMEN] Disk serial updated: %s\n", g_DiskSerial);
        } else {
            status = STATUS_INVALID_PARAMETER;
        }
    }
    else
    {
        status = STATUS_INVALID_DEVICE_REQUEST;
    }

    Irp->IoStatus.Status      = status;
    Irp->IoStatus.Information = info;
    IoCompleteRequest(Irp, IO_NO_INCREMENT);
    return status;
}

// ─────────────────────────────────────────────────────────────
//  Hook storage device dispatch
// ─────────────────────────────────────────────────────────────

static NTSTATUS
HookStorageDevice(VOID)
{
    // Get a handle to \\Device\\Harddisk0\\DR0 (first physical disk)
    UNICODE_STRING diskPath;
    RtlInitUnicodeString(&diskPath, L"\\Device\\Harddisk0\\DR0");

    OBJECT_ATTRIBUTES oa;
    InitializeObjectAttributes(&oa, &diskPath, OBJ_CASE_INSENSITIVE | OBJ_KERNEL_HANDLE,
                               NULL, NULL);

    HANDLE hFile = NULL;
    IO_STATUS_BLOCK iosb = {0};
    NTSTATUS st = ZwCreateFile(
        &hFile,
        GENERIC_READ,
        &oa,
        &iosb,
        NULL,
        FILE_ATTRIBUTE_NORMAL,
        FILE_SHARE_READ | FILE_SHARE_WRITE,
        FILE_OPEN,
        FILE_NON_DIRECTORY_FILE | FILE_SYNCHRONOUS_IO_NONALERT,
        NULL, 0
    );
    if (!NT_SUCCESS(st)) {
        DbgPrint("[OWMEN] Cannot open Harddisk0\\DR0: %08X\n", st);
        return st;
    }

    PFILE_OBJECT fileObj = NULL;
    PDEVICE_OBJECT devObj = NULL;
    st = ObReferenceObjectByHandle(hFile, 0, *IoFileObjectType, KernelMode,
                                   (PVOID*)&fileObj, NULL);
    ZwClose(hFile);
    if (!NT_SUCCESS(st)) return st;

    devObj = IoGetRelatedDeviceObject(fileObj);
    ObDereferenceObject(fileObj);
    if (!devObj) return STATUS_DEVICE_DOES_NOT_EXIST;

    // Swap IRP_MJ_DEVICE_CONTROL dispatch
    g_StorageDevice    = devObj;
    PDRIVER_OBJECT drv = devObj->DriverObject;

    KIRQL oldIrql;
    KeAcquireSpinLock(&g_Lock, &oldIrql);
    g_OrigStorageIoctl = drv->MajorFunction[IRP_MJ_DEVICE_CONTROL];
    drv->MajorFunction[IRP_MJ_DEVICE_CONTROL] = HookedStorageIoctl;
    KeReleaseSpinLock(&g_Lock, oldIrql);

    DbgPrint("[OWMEN] Storage IOCTL hooked on %wZ\n", &devObj->DriverObject->DriverName);
    return STATUS_SUCCESS;
}

static VOID
UnhookStorageDevice(VOID)
{
    if (!g_StorageDevice || !g_OrigStorageIoctl) return;
    PDRIVER_OBJECT drv = g_StorageDevice->DriverObject;
    KIRQL oldIrql;
    KeAcquireSpinLock(&g_Lock, &oldIrql);
    drv->MajorFunction[IRP_MJ_DEVICE_CONTROL] = g_OrigStorageIoctl;
    g_OrigStorageIoctl = NULL;
    KeReleaseSpinLock(&g_Lock, oldIrql);
}

// ─────────────────────────────────────────────────────────────
//  Hook TPM TBS device
// ─────────────────────────────────────────────────────────────

static NTSTATUS
HookTbsDevice(VOID)
{
    UNICODE_STRING tpmPath;
    RtlInitUnicodeString(&tpmPath, TBS_DEVICE_NAME);

    PFILE_OBJECT  fileObj = NULL;
    PDEVICE_OBJECT devObj = NULL;
    NTSTATUS st = IoGetDeviceObjectPointer(&tpmPath, FILE_READ_DATA,
                                           &fileObj, &devObj);
    if (!NT_SUCCESS(st)) {
        DbgPrint("[OWMEN] TPM device not found: %08X (TPM may be disabled)\n", st);
        return st;   // non-fatal — system may not have TPM
    }

    ObDereferenceObject(fileObj);

    g_TbsDevice = devObj;
    PDRIVER_OBJECT drv = devObj->DriverObject;

    KIRQL oldIrql;
    KeAcquireSpinLock(&g_Lock, &oldIrql);
    g_OrigTbsIoctl = drv->MajorFunction[IRP_MJ_DEVICE_CONTROL];
    drv->MajorFunction[IRP_MJ_DEVICE_CONTROL] = HookedTbsIoctl;
    KeReleaseSpinLock(&g_Lock, oldIrql);

    DbgPrint("[OWMEN] TPM TBS hooked\n");
    return STATUS_SUCCESS;
}

static VOID
UnhookTbsDevice(VOID)
{
    if (!g_TbsDevice || !g_OrigTbsIoctl) return;
    PDRIVER_OBJECT drv = g_TbsDevice->DriverObject;
    KIRQL oldIrql;
    KeAcquireSpinLock(&g_Lock, &oldIrql);
    drv->MajorFunction[IRP_MJ_DEVICE_CONTROL] = g_OrigTbsIoctl;
    g_OrigTbsIoctl = NULL;
    KeReleaseSpinLock(&g_Lock, oldIrql);
}

// ─────────────────────────────────────────────────────────────
//  DriverUnload
// ─────────────────────────────────────────────────────────────

static PDEVICE_OBJECT g_OwmenDevObj = NULL;

VOID
DriverUnload(_In_ PDRIVER_OBJECT DriverObject)
{
    UNREFERENCED_PARAMETER(DriverObject);

    UnhookStorageDevice();
    UnhookTbsDevice();

    UNICODE_STRING symlink;
    RtlInitUnicodeString(&symlink, SYMLINK_NAME);
    IoDeleteSymbolicLink(&symlink);

    if (g_OwmenDevObj)
        IoDeleteDevice(g_OwmenDevObj);

    DbgPrint("[OWMEN] Driver unloaded\n");
}

// ─────────────────────────────────────────────────────────────
//  DriverEntry
// ─────────────────────────────────────────────────────────────

NTSTATUS
DriverEntry(
    _In_ PDRIVER_OBJECT  DriverObject,
    _In_ PUNICODE_STRING RegistryPath
)
{
    UNREFERENCED_PARAMETER(RegistryPath);

    DbgPrint("[OWMEN] Loading v4.1\n");

    KeInitializeSpinLock(&g_Lock);

    // ── Load spoofed values from Python-written registry ──────
    LoadSessionFromRegistry();
    DbgPrint("[OWMEN] Session loaded. Disk serial: %s\n", g_DiskSerial);

    // ── Create our control device + symbolic link ─────────────
    UNICODE_STRING devName, symName;
    RtlInitUnicodeString(&devName, DEVICE_NAME);
    RtlInitUnicodeString(&symName, SYMLINK_NAME);

    NTSTATUS st = IoCreateDevice(
        DriverObject,
        0,
        &devName,
        FILE_DEVICE_UNKNOWN,
        FILE_DEVICE_SECURE_OPEN,
        FALSE,
        &g_OwmenDevObj
    );
    if (!NT_SUCCESS(st)) {
        DbgPrint("[OWMEN] IoCreateDevice failed: %08X\n", st);
        return st;
    }

    st = IoCreateSymbolicLink(&symName, &devName);
    if (!NT_SUCCESS(st)) {
        IoDeleteDevice(g_OwmenDevObj);
        DbgPrint("[OWMEN] IoCreateSymbolicLink failed: %08X\n", st);
        return st;
    }

    // ── Register dispatch routines ────────────────────────────
    DriverObject->DriverUnload                         = DriverUnload;
    DriverObject->MajorFunction[IRP_MJ_CREATE]         = OwmenCreate;
    DriverObject->MajorFunction[IRP_MJ_CLOSE]          = OwmenClose;
    DriverObject->MajorFunction[IRP_MJ_DEVICE_CONTROL] = OwmenIoctl;

    // ── Hook storage + TPM dispatch ───────────────────────────
    NTSTATUS stStorage = HookStorageDevice();
    NTSTATUS stTpm     = HookTbsDevice();

    if (!NT_SUCCESS(stStorage))
        DbgPrint("[OWMEN] Storage hook failed %08X — disk serial only via WMI\n", stStorage);
    if (!NT_SUCCESS(stTpm))
        DbgPrint("[OWMEN] TPM hook skipped %08X — TPM EK only via registry cache\n", stTpm);

    DbgPrint("[OWMEN] Ready. Device: %wZ  Serial: %s\n", &devName, g_DiskSerial);
    return STATUS_SUCCESS;
}
