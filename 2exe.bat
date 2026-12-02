set input=f_c
rem set /p input=file name:
cd /d %~dp0
mkdir out
cd out
rem pyinstaller32 -F ..\%input%.py
pyinstaller -F ..\%input%.py
copy .\dist\%input%.exe ..\
cd ..
rmdir /S /Q out
rmdir /S /Q  __pycache__
pause
