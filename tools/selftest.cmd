@echo off
rem Offline checks: bridge logic (selftest.py), the extension's page volume script (page_vol_test.js) and the Launcher's config reader/writer (ui_toml_test.js).
rem Safe while the bridge runs. Run after changing smc_bridge.py or web\app.js:  tools\selftest.cmd
setlocal
set PY=py -3.12
set CFG=smc_config.toml
if not exist %CFG% set CFG=smc_config.example.toml
cd /d "%~dp0.."
%PY% tools\selftest.py || exit /b 1
%PY% -c "import tomllib,json,sys; json.dump(tomllib.load(open(sys.argv[2],'rb')), open(sys.argv[1],'w'))" "%TEMP%\smc_cfg.json" %CFG% || exit /b 1
node tools\page_vol_test.js || exit /b 1
node tools\page_taps_test.js || exit /b 1
node tools\ui_toml_test.js %CFG% "%TEMP%\smc_cfg.json" "%TEMP%\smc_ui_saved.toml" || exit /b 1
%PY% -c "import tomllib,sys; sys.exit(0 if tomllib.load(open(sys.argv[2],'rb'))==tomllib.load(open(sys.argv[1],'rb')) else 1)" "%TEMP%\smc_ui_saved.toml" %CFG%
if errorlevel 1 (echo FAIL  the bridge reads a Launcher save differently & exit /b 1)
echo PASS  the bridge reads a Launcher save back identically
