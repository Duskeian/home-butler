[CmdletBinding()]
param()
$ErrorActionPreference='Stop'
[Console]::OutputEncoding=[Text.Encoding]::UTF8
$py=[IO.File]::ReadAllText((Join-Path $PSScriptRoot 'snapshot_readonly.py'))
$snap=[ordered]@{schema_version=1}
$map=[ordered]@{services='opencode';backup='opencode';door='door-monitor';inbox='ai-inbox'}
foreach($label in $map.Keys){
    $value=$py | ssh -o BatchMode=yes -o StrictHostKeyChecking=yes -o ConnectTimeout=5 root@192.168.1.2 "docker exec -i $($map[$label]) python3 - $label" 2>$null
    if($LASTEXITCODE -eq 0 -and $value){
        try {$snap[$label]=$value | ConvertFrom-Json -ErrorAction Stop} catch {$snap[$label]=@{}}
    } else {$snap[$label]=@{}}
}
$record=Join-Path $PSScriptRoot 'live-redacted-latest.json'
[IO.File]::WriteAllText($record,($snap | ConvertTo-Json -Depth 12),[Text.UTF8Encoding]::new($false))
python -X utf8 -B (Join-Path $PSScriptRoot 'butler_status.py') $record
exit $LASTEXITCODE
