// Drives the simulator through BusyTag.Lib: discovery, connect, LEDs, pattern, upload, display.
// Usage: dotnet run [-- <port>] [--fast]
//   without <port> the library's Linux discovery is used (needs the USB gadget).
using BusyTag.Lib;
using BusyTag.Lib.Util;

var argv = args.ToList();
// BUSYTAG_TRACE=<file>: write the library's Debug output (TX/RX lines) there; needs a Debug build.
if (Environment.GetEnvironmentVariable("BUSYTAG_TRACE") is { Length: > 0 } tracePath)
{
    System.Diagnostics.Trace.Listeners.Add(new System.Diagnostics.TextWriterTraceListener(tracePath));
    System.Diagnostics.Trace.AutoFlush = true;
}
var fast = argv.Remove("--fast");
var pause = fast ? 300 : 2500;
string? port = argv.FirstOrDefault();

if (port == null)
{
    using var manager = new BusyTagManager { EnableExperimentalLinuxSupport = true };
    var ports = await manager.FindBusyTagDevice();
    Console.WriteLine($"discovery: {(ports is { Count: > 0 } ? string.Join(", ", ports) : "nothing found")}");
    port = ports?.FirstOrDefault();
    if (port == null) return 1;
}

var device = new BusyTagDevice(port);
var ready = new TaskCompletionSource();
var writeDone = new TaskCompletionSource();
var uploaded = new TaskCompletionSource<bool>();
device.ReceivedDeviceBasicInformation += (_, _) => ready.TrySetResult();
device.WritingInStorage += (_, writing) => { if (!writing) writeDone.TrySetResult(); };
device.FileUploadFinished += (_, e) => uploaded.TrySetResult(e.Success);

async Task<bool> Upload(string path)
{
    uploaded = new TaskCompletionSource<bool>();
    writeDone = new TaskCompletionSource();
    await device.SendNewFile(path);
    var ok = await Task.WhenAny(uploaded.Task, Task.Delay(15000)) == uploaded.Task && uploaded.Task.Result;
    // Firmware v3.0 sends no WIS events; wait only if the device reported a write.
    if (device.IsWritingToStorage) await Task.WhenAny(writeDone.Task, Task.Delay(5000));
    return ok && !device.IsWritingToStorage;
}
device.ConnectionError += (_, e) => Console.WriteLine($"connection error: {e}");

int failures = 0;
void Check(bool ok, string what)
{
    Console.WriteLine($"{(ok ? "PASS" : "FAIL")}: {what}");
    if (!ok) failures++;
}

await device.Connect();
Check(await Task.WhenAny(ready.Task, Task.Delay(10000)) == ready.Task, "connected and initialised");
Console.WriteLine($"  name={device.DeviceName} fw={device.FirmwareVersion} image={device.CurrentImageName} " +
                  $"storage={device.FreeStorageSize}/{device.TotalStorageSize} files={device.FileList.Count}");
Check(device.DeviceName.StartsWith("busytag-"), "device name");
Check(device.FirmwareVersionFloat >= 3.0f, "firmware >= 3.0");

Check(await device.SendRgbColorAsync(0, 0, 255, 15), "blue on LEDs 0-3");
Check(await device.SendRgbColorAsync(255, 0, 0, 120), "red on LEDs 3-6");
await Task.Delay(pause);
Check((await device.GetSolidColorAsync()).Color == "FF0000", "read back solid colour");

var police = PatternListCommands.PatternList[PatternListCommands.PatternName.GetPolice1]!.PatternLines;
Check(await device.SetNewCustomPattern(police, true, false), "police pattern sent and played");
await Task.Delay(pause * 2);
Check((await device.GetCustomPatternAsync()).Count == police.Count, "read back pattern");

var running = PatternListCommands.PatternList[PatternListCommands.PatternName.GetGreenRunningLed]!.PatternLines;
Check(await device.SetNewCustomPattern(running, true, false), "green running light");
await Task.Delay(pause * 2);

var gif = Path.Combine(AppContext.BaseDirectory, "spinner.gif");
var sw = System.Diagnostics.Stopwatch.StartNew();
Check(await Upload(gif), "upload spinner.gif");
Console.WriteLine($"  upload took {sw.ElapsedMilliseconds} ms for {new FileInfo(gif).Length} bytes");
Check(await device.FileExistsInDeviceStorageAsync("spinner.gif"), "spinner.gif listed");
Check(await device.ShowPictureAsync("spinner.gif"), "show spinner.gif");
Check(device.CurrentImageName == "spinner.gif", "current image updated");
await Task.Delay(pause);
// The device refuses to overwrite the displayed file; the library switches away first.
Check(await Upload(gif), "re-upload displayed spinner.gif");
Check(await device.ShowPictureAsync("spinner.gif"), "show spinner.gif again");

Check(await device.SetDisplayBrightnessAsync(40), "brightness 40");
Check(await device.GetDisplayBrightnessAsync() == 40, "read back brightness");
await Task.Delay(pause);
Check(await device.SetBarOpacityAsync(100), "bar opacity 100");
Check(await device.SetToolbarItemAsync(1, true, 1), "toolbar temperature item on");
await Task.Delay(pause);

Check(await device.SetDisplayBrightnessAsync(100), "brightness back to 100");
Check(await device.SendRgbColorAsync(0x99, 0, 0, 127), "solid colour back to default");
Check(await device.ShowPictureAsync("def.png"), "back to def.png");
Check(await device.DeleteFile("spinner.gif"), "delete spinner.gif");

device.Disconnect();
Console.WriteLine(failures == 0 ? "ALL PASS" : $"{failures} FAILED");
return failures == 0 ? 0 : 1;
