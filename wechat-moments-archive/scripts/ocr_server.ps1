$OutputEncoding = [System.Text.Encoding]::UTF8
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
Add-Type -AssemblyName System.Runtime.WindowsRuntime
[Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType=WindowsRuntime] | Out-Null
[Windows.Storage.StorageFile, Windows.Storage, ContentType=WindowsRuntime] | Out-Null
[Windows.Graphics.Imaging.BitmapDecoder, Windows.Foundation, ContentType=WindowsRuntime] | Out-Null
$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object { $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0]
function Await($op, $type) {
  $m = $asTaskGeneric.MakeGenericMethod($type)
  $t = $m.Invoke($null, @($op))
  $t.Wait()
  $t.Result
}
$eng = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage("zh-Hans-CN")
while ($true) {
  $line = [Console]::In.ReadLine()
  if ($null -eq $line) { break }
  $f = $line.Trim()
  if ($f -eq '') { continue }
  if ($f -eq 'QUIT') { break }
  try {
    $full = [System.IO.Path]::GetFullPath($f)
    $file = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync($full)) ([Windows.Storage.StorageFile])
    $stream = Await ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
    $decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
    $bmp = Await ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
    $res = Await ($eng.RecognizeAsync($bmp)) ([Windows.Media.Ocr.OcrResult])
    $lines = New-Object System.Collections.ArrayList
    foreach ($ln in $res.Lines) {
      $words = @($ln.Words)
      $x = [int]($words[0].BoundingRect.X)
      $y = [int]($words[0].BoundingRect.Y)
      $w = [int](($words[-1].BoundingRect.X + $words[-1].BoundingRect.Width) - $x)
      $h = [int]($words[0].BoundingRect.Height)
      $txt = $ln.Text -replace '\s+', ' '; $txt = $txt -replace '(?<=[一-鿿，。！？：；（）、])\s+(?=[一-鿿，。！？：；（）、])', ''
      [void]$lines.Add([PSCustomObject]@{x=$x; y=$y; w=$w; h=$h; text=$txt})
    }
    $obj = [PSCustomObject]@{file=$f; ok=$true; lines=$lines}
    [Console]::Out.WriteLine(($obj | ConvertTo-Json -Compress -Depth 5))
    [Console]::Out.Flush()
    $stream.Dispose()
  } catch {
    [Console]::Out.WriteLine((@{file=$f; ok=$false; err=$_.Exception.Message} | ConvertTo-Json -Compress))
    [Console]::Out.Flush()
  }
}
