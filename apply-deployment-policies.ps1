param([switch]$RemoveLegacyPolicies)
$ErrorActionPreference = 'Stop'
function Invoke-Aws {
    param([string[]]$Arguments)
    $result = & aws @Arguments
    if ($LASTEXITCODE -ne 0) { throw "AWS command failed: $($Arguments -join ' ')" }
    return $result
}
$account = Invoke-Aws -Arguments @('sts','get-caller-identity','--query','Account','--output','text')
if ($account -ne '837780418987') { throw "Wrong AWS account: $account" }
$role = 'GithubActions'
Invoke-Aws -Arguments @('iam','get-role','--role-name',$role,'--query','Role.Arn','--output','text')
$master = Get-Content (Join-Path $PSScriptRoot 'deployment-permissions.json') -Raw | ConvertFrom-Json
function Make-Document($statements) {
    return ([ordered]@{Version=$master.Version;Statement=@($statements)} | ConvertTo-Json -Depth 100 -Compress)
}
$parts = New-Object 'System.Collections.Generic.List[string]'
$current = @()
foreach ($statement in $master.Statement) {
    $candidate = Make-Document ($current + @($statement))
    if ($candidate.Length -gt 6000) {
        if ($current.Count -eq 0) { throw 'Single statement exceeds policy limit' }
        $parts.Add((Make-Document $current))
        $current = @()
    }
    $current += $statement
    if ((Make-Document $current).Length -gt 6000) { throw 'Single statement exceeds policy limit' }
}
if ($current.Count -gt 0) { $parts.Add((Make-Document $current)) }
$names = @('medislot-bootstrap-core','medislot-bootstrap-ec2','medislot-bootstrap-iam','medislot-bootstrap-workflow')
if ($parts.Count -gt $names.Count) { throw 'Policy needs more than four parts; review before applying' }
# Reuse existing policy names; refuse to change policies shared with other identities.
foreach ($name in $names) {
    $arn = "arn:aws:iam::${account}:policy/$name"
    $existing = Invoke-Aws -Arguments @('iam','list-policies','--scope','Local','--query',"Policies[?Arn=='$arn'].Arn | [0]",'--output','text')
    if ($existing -and $existing -ne 'None') {
        $entities = Invoke-Aws -Arguments @('iam','list-entities-for-policy','--policy-arn',$arn,'--output','json') | Out-String | ConvertFrom-Json
        if (@($entities.PolicyUsers).Count -gt 0 -or @($entities.PolicyGroups).Count -gt 0 -or @($entities.PolicyRoles | Where-Object {$_.RoleName -ne $role}).Count -gt 0) { throw "Policy $name is shared; refusing to update" }
    }
}
for ($i=0; $i -lt $parts.Count; $i++) {
    $name=$names[$i]; $arn="arn:aws:iam::${account}:policy/$name"
    $temp=[IO.Path]::GetTempFileName()
    try {
        [IO.File]::WriteAllText($temp,$parts[$i],(New-Object System.Text.UTF8Encoding($false)))
        $document='file://' + $temp
        $existing=Invoke-Aws -Arguments @('iam','list-policies','--scope','Local','--query',"Policies[?Arn=='$arn'].Arn | [0]",'--output','text')
        if (-not $existing -or $existing -eq 'None') {
            Invoke-Aws -Arguments @('iam','create-policy','--policy-name',$name,'--policy-document',$document)
        } else {
            $versions=(Invoke-Aws -Arguments @('iam','list-policy-versions','--policy-arn',$arn,'--output','json') | Out-String | ConvertFrom-Json).Versions
            if ($versions.Count -ge 5) {
                $old=$versions | Where-Object {-not $_.IsDefaultVersion} | Sort-Object CreateDate | Select-Object -First 1
                Invoke-Aws -Arguments @('iam','delete-policy-version','--policy-arn',$arn,'--version-id',$old.VersionId)
            }
            Invoke-Aws -Arguments @('iam','create-policy-version','--policy-arn',$arn,'--policy-document',$document,'--set-as-default')
        }
        Invoke-Aws -Arguments @('iam','attach-role-policy','--role-name',$role,'--policy-arn',$arn)
    } finally { Remove-Item $temp -ErrorAction SilentlyContinue }
}
Invoke-Aws -Arguments @('iam','list-attached-role-policies','--role-name',$role,'--output','table')
# Optional cleanup only after a successful deployment and explicit opt-in.
if ($RemoveLegacyPolicies) {
    $inline=(Invoke-Aws -Arguments @('iam','list-role-policies','--role-name',$role,'--output','json') | Out-String | ConvertFrom-Json).PolicyNames
    foreach ($name in @('MediSlotBootstrapCore','MediSlotBootstrapIAM')) {
        if ($inline -contains $name) { Invoke-Aws -Arguments @('iam','delete-role-policy','--role-name',$role,'--policy-name',$name) }
    }
}
