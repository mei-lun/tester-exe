@echo off
rem Builds TestBox.InputController (x64, static CRT) with the installed Visual Studio C++
rem toolchain and Windows SDK. Nothing on the system is modified: the DLL is built but
rem never registered, and the tests never send real input unless --real-input is passed.
rem Usage: build.cmd [all^|dll^|tests]
rem   all     the DLL and the test program (default)
rem   dll     the DLL only
rem   tests   the test program (the DLL is rebuilt first; the tests activate it)
setlocal enableextensions
set "TARGET=%~1"
if "%TARGET%"=="" set "TARGET=all"
if "%TARGET%"=="all" goto target_ok
if "%TARGET%"=="dll" goto target_ok
if "%TARGET%"=="tests" goto target_ok
echo [error] unknown target "%TARGET%". Use all, dll or tests.
exit /b 1

:target_ok
set "HERE=%~dp0"
set "COMLIB=%HERE%..\comlib"
set "SRC=%HERE%src"
set "TESTS=%HERE%tests"
set "RES=%HERE%res"
set "MANIFEST=%HERE%manifest"
set "BUILD=%HERE%build"
set "IDL=%BUILD%\idl"
set "BIN=%HERE%bin\x64"
set "NAME=TestBox.InputController"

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

for %%d in ("%IDL%" "%BUILD%\obj\dll" "%BUILD%\obj\tests" "%BUILD%\tests" "%BIN%") do if not exist %%d mkdir %%d

set "FLAGS=/nologo /c /Brepro /MT /O2 /EHsc /std:c++17 /utf-8 /W4 /WX /permissive- /Zc:__cplusplus /DNOMINMAX /D_WIN32_WINNT=0x0A00 /DNDEBUG /I"%SRC%" /I"%COMLIB%" /I"%IDL%""
set "CFLAGS=/nologo /c /Brepro /MT /W3 /I"%IDL%""
set "LIBS=ole32.lib oleaut32.lib uuid.lib advapi32.lib user32.lib"

rem ---- IDL: C++ header, IID table and type library ----
midl /nologo /W4 /char signed /env x64 /Oicf /out "%IDL%" /header TestBoxInput_h.h /iid TestBoxInput_i.c /tlb TestBoxInput.tlb "%HERE%TestBoxInput.idl"
if errorlevel 1 exit /b 1

rem ---- DLL ----
rc /nologo /i "%IDL%" /i "%SRC%" /fo "%BUILD%\obj\dll\TestBoxInput.res" "%RES%\TestBoxInput.rc"
if errorlevel 1 exit /b 1
pushd "%BUILD%\obj\dll"
cl %FLAGS% "%SRC%\key_table.cpp" "%SRC%\sendinput_backend.cpp" "%SRC%\input_core.cpp" "%SRC%\controller_object.cpp" "%SRC%\dll.cpp" "%COMLIB%\comlib.cpp" "%COMLIB%\dpi.cpp"
set "RC=%errorlevel%"
cl %CFLAGS% "%IDL%\TestBoxInput_i.c"
if "%RC%"=="0" set "RC=%errorlevel%"
popd
if not "%RC%"=="0" exit /b 1
link /NOLOGO /Brepro /DLL /MACHINE:X64 /SUBSYSTEM:WINDOWS /INCREMENTAL:NO /MAP:"%BUILD%\obj\dll\%NAME%.map" /OUT:"%BIN%\%NAME%.dll" /IMPLIB:"%BUILD%\obj\dll\%NAME%.lib" /DEF:"%RES%\TestBoxInput.def" "%BUILD%\obj\dll\key_table.obj" "%BUILD%\obj\dll\sendinput_backend.obj" "%BUILD%\obj\dll\input_core.obj" "%BUILD%\obj\dll\controller_object.obj" "%BUILD%\obj\dll\dll.obj" "%BUILD%\obj\dll\comlib.obj" "%BUILD%\obj\dll\dpi.obj" "%BUILD%\obj\dll\TestBoxInput_i.obj" "%BUILD%\obj\dll\TestBoxInput.res" %LIBS%
if errorlevel 1 exit /b 1
rem 宿主直接消费的文件：C++ 头文件和 IID 表，以及免注册用的清单。
copy /y "%IDL%\TestBoxInput_h.h" "%BIN%\" >nul
copy /y "%IDL%\TestBoxInput_i.c" "%BIN%\" >nul
copy /y "%MANIFEST%\%NAME%.manifest" "%BIN%\" >nul
echo [ok] %BIN%\%NAME%.dll
if "%TARGET%"=="dll" goto done

rem ---- Tests: the same sources linked into the test program (fake backend, no input) ----
rc /nologo /i "%IDL%" /i "%TESTS%" /fo "%BUILD%\obj\tests\tests.res" "%TESTS%\tests.rc"
if errorlevel 1 exit /b 1
pushd "%BUILD%\obj\tests"
cl %FLAGS% "%SRC%\key_table.cpp" "%SRC%\sendinput_backend.cpp" "%SRC%\input_core.cpp" "%SRC%\controller_object.cpp" "%COMLIB%\comlib.cpp" "%COMLIB%\dpi.cpp" "%TESTS%\test_main.cpp" "%TESTS%\test_key_table.cpp" "%TESTS%\test_core.cpp" "%TESTS%\test_sendinput_backend.cpp" "%TESTS%\test_controller_object.cpp" "%TESTS%\test_activation.cpp"
set "RC=%errorlevel%"
cl %CFLAGS% "%IDL%\TestBoxInput_i.c"
if "%RC%"=="0" set "RC=%errorlevel%"
popd
if not "%RC%"=="0" exit /b 1
link /NOLOGO /Brepro /MACHINE:X64 /SUBSYSTEM:CONSOLE /INCREMENTAL:NO /MAP:"%BUILD%\tests\input_controller_tests.map" /OUT:"%BUILD%\tests\input_controller_tests.exe" "%BUILD%\obj\tests\key_table.obj" "%BUILD%\obj\tests\sendinput_backend.obj" "%BUILD%\obj\tests\input_core.obj" "%BUILD%\obj\tests\controller_object.obj" "%BUILD%\obj\tests\comlib.obj" "%BUILD%\obj\tests\dpi.obj" "%BUILD%\obj\tests\test_main.obj" "%BUILD%\obj\tests\test_key_table.obj" "%BUILD%\obj\tests\test_core.obj" "%BUILD%\obj\tests\test_sendinput_backend.obj" "%BUILD%\obj\tests\test_controller_object.obj" "%BUILD%\obj\tests\test_activation.obj" "%BUILD%\obj\tests\TestBoxInput_i.obj" "%BUILD%\obj\tests\tests.res" %LIBS%
if errorlevel 1 exit /b 1
rem 免注册激活：测试程序清单引用同目录下的 DLL。
copy /y "%BIN%\%NAME%.dll" "%BUILD%\tests\" >nul
echo [ok] %BUILD%\tests\input_controller_tests.exe

:done
exit /b 0
