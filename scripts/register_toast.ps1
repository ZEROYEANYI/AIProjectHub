param(

    [string]$HubRoot = ""

)



$ErrorActionPreference = "Stop"

if (-not $HubRoot) { $HubRoot = Split-Path -Parent $PSScriptRoot }

$HubRoot = (Resolve-Path $HubRoot).Path

$Aumid = "ProjectHub.Desktop"



$startMenu = Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs"

$shortcutPath = Join-Path $startMenu "ProjectHub.lnk"

$powershell = Join-Path $env:SystemRoot "System32\WindowsPowerShell\v1.0\powershell.exe"



$shell = New-Object -ComObject WScript.Shell

$shortcut = $shell.CreateShortcut($shortcutPath)

$shortcut.TargetPath = $powershell

$shortcut.Arguments = "-NoProfile -WindowStyle Hidden -Command `"Start-Sleep -Milliseconds 200`""

$shortcut.WorkingDirectory = $HubRoot

$shortcut.IconLocation = "$env:SystemRoot\System32\shell32.dll,13"

$shortcut.Description = "ProjectHub"

$shortcut.Save()



Add-Type @"

using System;

using System.Runtime.InteropServices;



[ComImport, Guid("886D8EEB-8CF2-4446-8D02-CDBA1DBDCF99"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]

public interface IPropertyStore {

    void GetCount(out uint cProps);

    void GetAt(uint iProp, out PROPERTYKEY pkey);

    void GetValue(ref PROPERTYKEY key, out PROPVARIANT pv);

    void SetValue(ref PROPERTYKEY key, ref PROPVARIANT pv);

    void Commit();

}



[StructLayout(LayoutKind.Sequential, Pack = 4)]

public struct PROPERTYKEY { public Guid fmtid; public uint pid; }



[StructLayout(LayoutKind.Explicit)]

public struct PROPVARIANT {

    [FieldOffset(0)] public ushort vt;

    [FieldOffset(8)] public IntPtr pointerValue;

}



public static class AumidShortcut {

    [DllImport("shell32.dll", CharSet = CharSet.Unicode, PreserveSig = false)]

    static extern IPropertyStore SHGetPropertyStoreFromParsingName(

        string path, IntPtr pbc, uint flags, ref Guid riid);



    [DllImport("ole32.dll")]

    static extern int PropVariantClear(ref PROPVARIANT pv);



    public static void Set(string path, string aumid) {

        Guid iid = new Guid("886D8EEB-8CF2-4446-8D02-CDBA1DBDCF99");

        IPropertyStore store = SHGetPropertyStoreFromParsingName(path, IntPtr.Zero, 2, ref iid);

        PROPERTYKEY key = new PROPERTYKEY();

        key.fmtid = new Guid("9F4C2855-9F79-4B39-A8D0-E1D42DE1D5F3");

        key.pid = 5;

        PROPVARIANT value = new PROPVARIANT();

        value.vt = 31;

        value.pointerValue = Marshal.StringToCoTaskMemUni(aumid);

        try {

            store.SetValue(ref key, ref value);

            store.Commit();

        } finally {

            PropVariantClear(ref value);

            Marshal.ReleaseComObject(store);

        }

    }

}

"@



[AumidShortcut]::Set($shortcutPath, $Aumid)



$protocolKey = "HKCU:\Software\Classes\projecthub"

New-Item -Path $protocolKey -Force | Out-Null

Set-ItemProperty -Path $protocolKey -Name "(Default)" -Value "URL:ProjectHub Focus"

New-ItemProperty -Path $protocolKey -Name "URL Protocol" -Value "" -PropertyType String -Force | Out-Null

New-Item -Path "$protocolKey\shell\open\command" -Force | Out-Null

$focusScript = Join-Path $HubRoot "scripts\focus_task.ps1"

$focusVbs = Join-Path $HubRoot "scripts\focus_task.vbs"

$wscript = Join-Path $env:SystemRoot "System32\wscript.exe"

$command = "`"$wscript`" //B //Nologo `"$focusVbs`" `"$focusScript`" `"%1`""
Set-ItemProperty -Path "$protocolKey\shell\open\command" -Name "(Default)" -Value $command



Write-Output "AUMID=$Aumid"

Write-Output "SHORTCUT=$shortcutPath"

Write-Output "PROTOCOL=projecthub"

