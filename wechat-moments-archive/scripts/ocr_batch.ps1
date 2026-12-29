param([string[]]$Files)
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
foreach ($f in ($Files -split ",")) {
  if ([string]::IsNullOrWhiteSpace($f)) { continue }
  try {
    $file = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync((Resolve-Path -LiteralPath $f).ProviderPath)) ([Windows.Storage.StorageFile])
    $stream = Await ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
    $decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
    $bmp = Await ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
    $res = Await ($eng.RecognizeAsync($bmp)) ([Windows.Media.Ocr.OcrResult])
    $lines = @()
    foreach ($line in $res.Lines) {
      $words = @($line.Words)
      $x = [int]($words[0].BoundingRect.X)
      $y = [int]($words[0].BoundingRect.Y)
      $w = [int](($words[-1].BoundingRect.X + $words[-1].BoundingRect.Width) - $x)
      $h = [int]($words[0].BoundingRect.Height)
      $txt = $line.Text -replace '(?<=[\u4e00-\u9fff\uff0c\u3002\uff01\uff1f\uff1a\uff1b])\s+(?=[\u4e00-\u9fff\uff0c\u3002\uff01\uff1f\uff1a\uff1b])', ''
      $lines += [PSCustomObject]@{x=$x; y=$y; w=$w; h=$h; text=$txt}
    }
    $obj = [PSCustomObject]@{file=(Resolve-Path -LiteralPath $f).ProviderPath; ok=$true; lines=@($lines)}
    Write-Output ($obj | ConvertTo-Json -Compress -Depth 5)
    $stream.Dispose()
  } catch {
    Write-Output (@{file=$f; ok=$false; err=$_.Exception.Message} | ConvertTo-Json -Compress)
  }
}
