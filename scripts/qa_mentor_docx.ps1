param(
    [Parameter(Mandatory=$true)][string]$InputDocx,
    [Parameter(Mandatory=$true)][string]$QaDirectory
)
$ErrorActionPreference = 'Stop'
New-Item -ItemType Directory -Path $QaDirectory -Force | Out-Null
$copy = Join-Path $QaDirectory 'word-repaginated.docx'
$pdf = Join-Path $QaDirectory 'word-preview.pdf'
Copy-Item -LiteralPath $InputDocx -Destination $copy -Force
$word = $null
$document = $null
try {
    # Own a new instance and only the copied output document.
    $word = New-Object -ComObject Word.Application
    $word.Visible = $false
    $word.DisplayAlerts = 0
    $document = $word.Documents.Open($copy, $false, $false)
    $document.Repaginate()
    $pages = $document.ComputeStatistics(2)
    $document.ExportAsFixedFormat($pdf, 17)
    $document.Save()
    $result = @{pages=$pages; word_version=$word.Version; input=$InputDocx; copy=$copy; pdf=$pdf}
    $result | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $QaDirectory 'word-qa.json') -Encoding utf8
    $result | ConvertTo-Json
    if ($pages -gt 3) { throw "Report exceeds three pages: $pages" }
} finally {
    if ($null -ne $document) { $document.Close(0) }
    if ($null -ne $word) { $word.Quit() }
}
