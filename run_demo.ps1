# sobe a demo inteira no Windows: docker (mosquitto + hapi), servicos em janelas separadas, dashboard e o replay
# uso (na raiz do repo):  powershell -ExecutionPolicy Bypass -File .\run_demo.ps1
# outra noite:            powershell -ExecutionPolicy Bypass -File .\run_demo.ps1 -Subject 018

param(
    [string]$Subject = "002",
    [int]$Speed = 120
)

$root = $PSScriptRoot
Set-Location $root
$py = Join-Path $root ".venv\Scripts\python.exe"

# 1. venv e dependencias
if (-not (Test-Path $py)) {
    Write-Host "venv nao encontrado em .venv. Rode antes: py -3.11 -m venv .venv" -ForegroundColor Red
    exit 1
}
Write-Host "instalando/conferindo dependencias..." -ForegroundColor Cyan
& $py -m pip install -q -r requirements.txt

# 2. docker: mosquitto + hapi
Write-Host "subindo mosquitto e hapi (docker compose)..." -ForegroundColor Cyan
docker compose up -d
if ($LASTEXITCODE -ne 0) {
    Write-Host "docker compose falhou. O Docker Desktop esta aberto?" -ForegroundColor Red
    exit 1
}

# 3. espera o hapi responder (demora ~1 min na primeira vez)
Write-Host "esperando o HAPI FHIR em http://localhost:8080/fhir ..." -ForegroundColor Cyan
$ok = $false
for ($i = 0; $i -lt 60; $i++) {
    try {
        $r = Invoke-WebRequest -Uri "http://localhost:8080/fhir/metadata" -UseBasicParsing -TimeoutSec 5
        if ($r.StatusCode -eq 200) { $ok = $true; break }
    } catch {}
    Start-Sleep -Seconds 5
}
if (-not $ok) {
    Write-Host "HAPI nao respondeu em 5 min. Veja: docker compose logs hapi" -ForegroundColor Red
    exit 1
}
Write-Host "HAPI ok" -ForegroundColor Green

# 4. cada servico numa janela propria (pra ver os logs na demo)
function Start-Window($title, $command) {
    $cmd = "`$host.UI.RawUI.WindowTitle = '$title'; Set-Location '$root'; $command"
    Start-Process powershell -ArgumentList "-NoExit", "-Command", $cmd
}
Start-Window "decisao (IA)" "& '$py' ai/decision_service.py --serve"
Start-Window "gateway FHIR" "& '$py' fhir/fhir_gateway.py"
Start-Window "edge (celular)" "& '$py' iot/edge_consumer.py"
Start-Window "dashboard" "& '$py' -m streamlit run dashboard/app.py"

# 5. espera os servicos conectarem e toca a noite
Start-Sleep -Seconds 8
Write-Host "tocando a noite $Subject a ${Speed}x ..." -ForegroundColor Cyan
& $py iot/publisher.py --subject $Subject --speed $Speed

Write-Host ""
Write-Host "pronto. Abra o dashboard em http://localhost:8501" -ForegroundColor Green
Write-Host "outros cenarios (com as janelas abertas):" -ForegroundColor Green
Write-Host "  alta:    .venv\Scripts\python.exe iot/publisher.py --subject 018 --speed $Speed"
Write-Host "  repetir: .venv\Scripts\python.exe iot/inject_artifacts.py --publish --subject 010 --profile heavy --speed $Speed"
Write-Host "zerar o FHIR: docker compose rm -sf hapi; docker compose up -d hapi"
