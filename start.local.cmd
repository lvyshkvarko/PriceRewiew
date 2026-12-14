@echo off
rem Data lives outside OneDrive so sync cannot catch the database mid-write.
if not defined PRICE_BOT_DATA set "PRICE_BOT_DATA=%LOCALAPPDATA%\PriceWatchBot\data"
rem 1 = anyone can use the bot; the owner gets the admin panel.
if not defined PRICE_BOT_PUBLIC set "PRICE_BOT_PUBLIC=1"
rem Operator named in the privacy policy, e.g. "ИП Иванов Иван Иванович, ИНН 000000000000".
rem if not defined PRICE_BOT_OPERATOR set "PRICE_BOT_OPERATOR=..."
