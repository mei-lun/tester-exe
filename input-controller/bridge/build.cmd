@echo off
rem Builds HIDDriverBridge (x64, static CRT) using the installed Visual Studio C++
rem toolchain and Windows SDK. Nothing on the system is modified.
rem Usage: build.cmd [all^|bridge^|tests]
rem   all     bridge executable, upstream test program and unit tests (default)
rem   bridge  bridge executable and upstream test program
rem   tests   unit tests only (they link both real backends, so the upstream library is built too)
setlocal enableextensions
set "TARGET=%~1"
if "%TARGET%"=="" set "TARGET=all"
if "%TARGET%"=="all" goto target_ok
if "%TARGET%"=="bridge" goto target_ok
if "%TARGET%"=="tests" goto target_ok
echo [error] unknown target "%TARGET%". Use all, bridge or tests.
exit /b 1

:target_ok
set "HERE=%~dp0"
set "BUILD=%HERE%build"
set "BIN=%HERE%..\bin"
set "SRC=%HERE%src"
set "TESTS=%HERE%tests"
set "TP=%HERE%third_party"
set "UPLIB=%TP%\HIDDriver\HIDDriverLib"
set "UPOUT=%TP%\HIDDriver\HIDDriverLibTest"

set "VSWHERE=%ProgramFiles(x86)%\Microsoft Visual Studio\Installer\vswhere.exe"
if not exist "%VSWHERE%" (
    echo [error] vswhere.exe not found. Install the Visual Studio C++ build tools first.
    exit /b 1
)
set "VSPATH="
for /f "usebackq delims=" %%i in (`"%VSWHERE%" -latest -prerelease -products * -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath`) do set "VSPATH=%%i"
if not defined VSPATH (
    echo [error] No Visual Studio installation with the x64 C++ toolchain was found.
    exit /b 1
)
call "%VSPATH%\VC\Auxiliary\Build\vcvars64.bat" >nul
if errorlevel 1 (
    echo [error] vcvars64.bat failed.
    exit /b 1
)

echo [info] Visual Studio:  %VSPATH%
echo [info] MSVC toolset:    %VCToolsVersion%
echo [info] Windows SDK:     %WindowsSDKVersion%

for %%d in ("%BUILD%\obj\lib" "%BUILD%\obj\bridge" "%BUILD%\obj\tests" "%BUILD%\upstream-test" "%BUILD%\tests" "%BIN%") do if not exist %%d mkdir %%d

set "LIBS=hid.lib cfgmgr32.lib advapi32.lib user32.lib"
rem Upstream mouse.cpp / keyboard.cpp mix UTF-8 and GBK comment lines (comments only, no string
rem literals), so they are read as GBK explicitly instead of /utf-8. The upstream project builds
rem with CharacterSet=Unicode (device.cpp relies on the W variants of the cfgmgr32/CreateFile macros).
set "UPSTREAM_FLAGS=/nologo /c /Brepro /MT /O2 /EHsc /std:c++17 /source-charset:.936 /execution-charset:utf-8 /W3 /DUNICODE /D_UNICODE /DNOMINMAX /D_WIN32_WINNT=0x0A00 /DNDEBUG /I"%UPLIB%""
set "FLAGS=/nologo /c /Brepro /MT /O2 /EHsc /std:c++17 /utf-8 /W4 /WX /permissive- /Zc:__cplusplus /DNOMINMAX /D_WIN32_WINNT=0x0A00 /DNDEBUG /I"%SRC%" /I"%TP%" /I"%UPLIB%""
set "LIB_OBJS=%BUILD%\obj\lib\device.obj %BUILD%\obj\lib\mouse.obj %BUILD%\obj\lib\keyboard.obj %BUILD%\obj\lib\registry.obj"

rem The upstream library is compiled at its own warning level and left unmodified.
pushd "%BUILD%\obj\lib"
cl %UPSTREAM_FLAGS% "%UPLIB%\device.cpp" "%UPLIB%\mouse.cpp" "%UPLIB%\keyboard.cpp" "%UPLIB%\registry.cpp"
set "RC=%errorlevel%"
popd
if not "%RC%"=="0" exit /b 1

if "%TARGET%"=="tests" goto tests

pushd "%BUILD%\obj\bridge"
cl %FLAGS% "%SRC%\main.cpp" "%SRC%\protocol.cpp" "%SRC%\key_table.cpp" "%SRC%\sendinput_backend.cpp" "%SRC%\hiddriver_backend.cpp" "%SRC%\bridge_core.cpp" "%SRC%\session.cpp"
set "RC=%errorlevel%"
popd
if not "%RC%"=="0" exit /b 1

link /NOLOGO /Brepro /SUBSYSTEM:CONSOLE /OUT:"%BIN%\HIDDriverBridge.exe" "%BUILD%\obj\bridge\main.obj" "%BUILD%\obj\bridge\protocol.obj" "%BUILD%\obj\bridge\key_table.obj" "%BUILD%\obj\bridge\sendinput_backend.obj" "%BUILD%\obj\bridge\hiddriver_backend.obj" "%BUILD%\obj\bridge\bridge_core.obj" "%BUILD%\obj\bridge\session.obj" %LIB_OBJS% %LIBS%
if errorlevel 1 exit /b 1
echo [ok] %BIN%\HIDDriverBridge.exe

rem Upstream HIDDriverLibTest, built unmodified to prove the library still compiles and links.
pushd "%BUILD%\upstream-test"
cl %UPSTREAM_FLAGS% "%UPOUT%\HIDDriverLibTest.cpp"
set "RC=%errorlevel%"
popd
if not "%RC%"=="0" exit /b 1
link /NOLOGO /Brepro /SUBSYSTEM:CONSOLE /OUT:"%BUILD%\upstream-test\HIDDriverLibTest.exe" "%BUILD%\upstream-test\HIDDriverLibTest.obj" %LIB_OBJS% %LIBS%
if errorlevel 1 exit /b 1
echo [ok] %BUILD%\upstream-test\HIDDriverLibTest.exe

if "%TARGET%"=="bridge" goto done

:tests
pushd "%BUILD%\obj\tests"
cl %FLAGS% "%SRC%\protocol.cpp" "%SRC%\key_table.cpp" "%SRC%\sendinput_backend.cpp" "%SRC%\hiddriver_backend.cpp" "%SRC%\bridge_core.cpp" "%SRC%\session.cpp" "%TESTS%\test_main.cpp" "%TESTS%\test_protocol.cpp" "%TESTS%\test_core.cpp" "%TESTS%\test_session.cpp" "%TESTS%\test_sendinput_backend.cpp" "%TESTS%\test_hiddriver_backend.cpp"
set "RC=%errorlevel%"
popd
if not "%RC%"=="0" exit /b 1
link /NOLOGO /Brepro /SUBSYSTEM:CONSOLE /OUT:"%BUILD%\tests\hidbridge_tests.exe" "%BUILD%\obj\tests\protocol.obj" "%BUILD%\obj\tests\key_table.obj" "%BUILD%\obj\tests\sendinput_backend.obj" "%BUILD%\obj\tests\hiddriver_backend.obj" "%BUILD%\obj\tests\bridge_core.obj" "%BUILD%\obj\tests\session.obj" "%BUILD%\obj\tests\test_main.obj" "%BUILD%\obj\tests\test_protocol.obj" "%BUILD%\obj\tests\test_core.obj" "%BUILD%\obj\tests\test_session.obj" "%BUILD%\obj\tests\test_sendinput_backend.obj" "%BUILD%\obj\tests\test_hiddriver_backend.obj" %LIB_OBJS% %LIBS%
if errorlevel 1 exit /b 1
echo [ok] %BUILD%\tests\hidbridge_tests.exe

:done
exit /b 0
