$Action = New-ScheduledTaskAction `
  -Execute "C:\dev\devops-orchestrator\.venv-win\Scripts\pythonw.exe" `
  -Argument "C:\dev\devops-orchestrator\src\orchestrator.py" `
  -WorkingDirectory "C:\dev\devops-orchestrator"

$Trigger = New-ScheduledTaskTrigger -AtStartup
$Trigger.Delay = "PT60S"

$Settings = New-ScheduledTaskSettingsSet `
  -AllowStartIfOnBatteries `
  -DontStopIfGoingOnBatteries `
  -RestartCount 999 `
  -RestartInterval (New-TimeSpan -Minutes 1)

Register-ScheduledTask -TaskName "DevOpsOrchestrator" -Action $Action -Trigger $Trigger -Settings $Settings -RunLevel Highest -Force
