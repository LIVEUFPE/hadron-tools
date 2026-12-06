@echo off
rem Abre o painel termico. Feche esta janela para encerrar o painel.
title Painel termico Hadron
cd /d "%~dp0"
python painel\painel_termico.py %*
if errorlevel 1 pause
