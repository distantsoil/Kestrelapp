# Error codes

Each code below names one problem Kestrel can report, such as `STA-006`. Find the code to see what happened and what you can do. A code never changes meaning and is never reused.

This page is generated from Kestrel's list of codes by `scripts/error_codes_table.py`. Do not edit it by hand.

## Starting Kestrel (STA)

| Code | What happened | What to do |
|---|---|---|
| <a id="sta-001"></a>STA-001 | **The last start is still closing.** Kestrel's local server from the last attempt was still closing, so Kestrel did not start a second one. | Wait a moment, then choose Try again. |
| <a id="sta-002"></a>STA-002 | **Kestrel did not start twice in a row.** Kestrel could not start the last two times. | Choose Start with optional features off. Your roles, settings and files stay as they are. |
| <a id="sta-003"></a>STA-003 | **Your data is from a newer version.** Your data was saved by a newer version of Kestrel than the one you opened. | Choose Download latest and install it, then open Kestrel again. Your data stays as it is. |
| <a id="sta-004"></a>STA-004 | **Kestrel could not open your data.** Kestrel could not open your data on this computer while it was starting. | Choose Try again. If it stops again, choose Show details to see the step that stopped, and include the log file from Open logs folder when you ask for help. |
| <a id="sta-005"></a>STA-005 | **Another app is using the connection.** Another app was using the connection Kestrel needs on this computer. | Close other apps, then choose Try again. |
| <a id="sta-006"></a>STA-006 | **The local server did not answer.** Kestrel's local server did not answer in time, or stopped while it was starting. | If the card says the server did not answer in time, choose Try again. If it says the server stopped while starting, fix the cause named in Show details first, then choose Try again. |
| <a id="sta-007"></a>STA-007 | **The last session is still closing.** A relaunch waited a minute, but the last Kestrel session had not finished closing. | Wait a moment, then choose Try again. |
| <a id="sta-008"></a>STA-008 | **The start was canceled.** You chose Cancel while Kestrel was starting, so it stopped on purpose. | Choose Try again to start Kestrel, or Quit to close it. |
| <a id="sta-009"></a>STA-009 | **A Kestrel command is running.** A Kestrel command in a terminal window is working with Kestrel's data, so the app did not start beside it. | Wait for the command to finish, or press Ctrl+C in its terminal window, then choose Try again. |

## Your data, backup and restore (DAT)

| Code | What happened | What to do |
|---|---|---|
| <a id="dat-001"></a>DAT-001 | **Backup file not usable.** The file chosen for restore is not a Kestrel backup that Kestrel can read. Nothing was changed. | Choose a backup that Kestrel made, from Settings, Your data. If the file came from another computer, copy it again and retry. |
| <a id="dat-002"></a>DAT-002 | **Data file not copied.** Kestrel's data file is a link, is not a plain file, or has a second name, so the backup did not copy it. | If you moved or linked Kestrel's data folder, put it back where Kestrel made it, then try again. Otherwise save diagnostics from Settings and report it. |
| <a id="dat-003"></a>DAT-003 | **Kestrel was busy.** A run, a restore or another reset was in progress, so nothing was deleted. | Wait for the current work to finish, then try again. |
| <a id="dat-004"></a>DAT-004 | **Backup before reset failed.** Kestrel always makes a backup before a reset. That backup could not be made, so nothing was deleted. | Check that the computer has free disk space, then try again. If it fails again, save diagnostics from Settings and report it. |
| <a id="dat-005"></a>DAT-005 | **Learning key not usable.** Kestrel could not use the key that protects what it learned from your choices. It left the key as it was. | Restart Kestrel. If this comes back, save diagnostics from Settings and report it. |
| <a id="dat-006"></a>DAT-006 | **Profile change not saved.** Kestrel could not save that change, so your profile stays as it was. | Check the fields the page points to, then save again. |
| <a id="dat-007"></a>DAT-007 | **Nothing to undo.** There is no earlier version of your profile to go back to, or it could not be read. Nothing changed. | Make the change yourself on the Profile page. |
| <a id="dat-008"></a>DAT-008 | **Data file could not be checked.** Kestrel could not read the details of its data file, so the backup did not copy it. | Check that the computer has free disk space and that Kestrel's data folder is where Kestrel made it, then try again. If it fails again, save diagnostics from Settings and report it. |
| <a id="dat-011"></a>DAT-011 | **Data changed, but setup needs attention.** The database change finished. Some files or setup steps could not be finished. | Restart Kestrel. Your earlier data was saved before anything changed; the message where you started the change says where. |

## AI models (MDL)

| Code | What happened | What to do |
|---|---|---|
| <a id="mdl-001"></a>MDL-001 | **The AI request did not finish.** A request to an AI model did not finish, and Kestrel could not tell the exact cause from the kind of failure. | Try again. If it keeps happening, run the checks on the Models page and include the details when you ask for help. |
| <a id="mdl-002"></a>MDL-002 | **The local AI stopped while loading.** The AI engine on this computer stopped while it was loading the model. | Restart Ollama, then try again. If it keeps happening, pick a smaller model on the Models page. |
| <a id="mdl-003"></a>MDL-003 | **The AI took too long to answer.** A request to an AI model waited longer than Kestrel allows, so Kestrel stopped waiting. | Try again. A large model on a busy computer can be slow, and a smaller model on the Models page answers sooner. |
| <a id="mdl-004"></a>MDL-004 | **Kestrel could not reach the AI.** Kestrel could not connect to the service that runs the AI model. | If you use models on this computer, open Ollama. If you use an online model, check that this computer is online. Then try again. |
| <a id="mdl-005"></a>MDL-005 | **The AI service asked Kestrel to slow down.** The service that runs the model said it had too many requests and asked Kestrel to wait. | Wait a minute, then try again. |
| <a id="mdl-006"></a>MDL-006 | **A model download or build stalled.** The AI engine on this computer sent no progress on a model download or build for a long time, so Kestrel stopped waiting. | Choose Try again. If it stalls again, check that this computer is online and that Ollama is still open. |
| <a id="mdl-007"></a>MDL-007 | **The local AI engine reported an error.** The AI engine on this computer answered a model download or build with an error of its own. | Read the message beside the code, check the model name and the free disk space, then choose Try again. |
| <a id="mdl-008"></a>MDL-008 | **The built-in search model is missing or damaged.** The small model Kestrel uses on this computer to compare your text is missing or damaged. It always runs on this computer, even when you use an online model. | Reinstall Kestrel, then try again. |
| <a id="mdl-009"></a>MDL-009 | **Another setup step is still running.** Kestrel runs one setup step at a time, and another was still running, so this one did not start. | Wait for the running step to finish, then try again. |

## Online models and consent (ONL)

| Code | What happened | What to do |
|---|---|---|
| <a id="onl-001"></a>ONL-001 | **The online service did not accept the key.** The online service said the API key Kestrel sent is not valid or not allowed. | Check the key for that service under Settings, Online models, then try again. |
| <a id="onl-002"></a>ONL-002 | **The online account cannot pay for this request.** The online service said the account is out of credit, over its limit, or short of the credit this request needs. | Add credit or raise the limit with the provider, then try again. |
| <a id="onl-003"></a>ONL-003 | **Nothing was sent: the send was not confirmed.** Kestrel sent nothing online because the dialog that says what will be sent was not confirmed. | Open the dialog again, read what would be sent, tick the box and confirm. |
| <a id="onl-004"></a>ONL-004 | **Nothing was sent: the destination changed.** Kestrel sent nothing online because the model or online service changed after the dialog opened. | Press the button again to see what would be sent now, then confirm. |
| <a id="onl-005"></a>ONL-005 | **Nothing was sent: confidential mode held it.** Kestrel sent nothing online because confidential mode is on and no current employer is chosen. | Choose your current employer in Settings, then try again. |
| <a id="onl-006"></a>ONL-006 | **Nothing was sent: online models are off.** Kestrel sent nothing online because online models are off. | Choose Accept and turn on online models under Settings, Online models, or pick a model on this computer. |
| <a id="onl-007"></a>ONL-007 | **Online models cannot run yet.** You asked for a run on an online model, but online models are not ready to run, so Kestrel sent nothing. | Read the reason beside the code, finish that step under Settings, Online models, then try again. |
| <a id="onl-008"></a>ONL-008 | **The online model list could not be shown.** Kestrel could not show the list of models for this online service. | Check that a key is saved for the service under Settings, This computer, and that this computer is online. Then try again. |
| <a id="onl-009"></a>ONL-009 | **The key was not saved.** Kestrel refused to save what you entered as a key, so nothing was stored. | Paste the key again on one line, with no extra characters, and save it again. |
| <a id="onl-010"></a>ONL-010 | **The subscription action could not be used.** Kestrel could not read the action for the online subscription, so nothing changed. | Open the subscription controls again and retry. |
| <a id="onl-011"></a>ONL-011 | **Your ChatGPT plan has reached a usage limit.** The ChatGPT plan said its usage limit had been reached. | Check Usage in ChatGPT. When usage is available again, use Score again. |
| <a id="onl-012"></a>ONL-012 | **Your Claude plan has reached a usage limit.** Claude Code said the plan had reached its usage limit. | Check usage in Claude. When usage is available again, use Score again. |

## Job sources and searches (SRC)

| Code | What happened | What to do |
|---|---|---|
| <a id="src-001"></a>SRC-001 | **This source's setup is not valid.** Kestrel could not use how this source is set up, so it did not check it. | Open the source, fix its setup, then check it again. Remove it and add it again if you are not sure what is wrong. |
| <a id="src-002"></a>SRC-002 | **The site asked Kestrel to slow down.** The site said it was getting too many requests, so this check stopped early. | Do nothing. Kestrel tries again on the next check and waits longer between requests. |
| <a id="src-003"></a>SRC-003 | **The site had a server problem.** The site answered with a server error, so this check stopped early. | Do nothing. Kestrel tries again on the next check. If it keeps happening, the site may be down. |
| <a id="src-004"></a>SRC-004 | **The site took too long to answer.** The site did not answer in time, so this check stopped early. | Do nothing. Kestrel tries again on the next check. Check your internet connection if every source does this. |
| <a id="src-005"></a>SRC-005 | **The site does not allow reading this page.** The site's rules ask programs not to read this page, so Kestrel did not open it. | Open the posting in your browser instead, or turn this source off. |
| <a id="src-006"></a>SRC-006 | **This source needs a key of your own.** This board needs a key of your own, and it is missing or the board turned it down. | Open Sources, find the board under Sources that need your own key, and save a key the board accepts. |
| <a id="src-007"></a>SRC-007 | **The daily limit for this source is used.** This source allows only a few checks a day, and today's are used. | Do nothing. Kestrel checks again tomorrow. |
| <a id="src-008"></a>SRC-008 | **The page was not found.** Kestrel could not find this page or board at the saved address. It may have moved. | Open the site in your browser and add the source again from its current address. |
| <a id="src-009"></a>SRC-009 | **Part of the check did not finish.** This check stopped before it read everything the source offered. | Do nothing. Kestrel tries again on the next check. |
| <a id="src-010"></a>SRC-010 | **Kestrel could not read this source.** The last check of this source did not work. | Do nothing. Kestrel tries again on the next check. If it keeps failing, remove the source and add it again. |
| <a id="src-011"></a>SRC-011 | **A posting could not be saved.** Kestrel read a posting from this source but could not save it. | Do nothing. Kestrel tries again on the next check. The other postings were saved. |
| <a id="src-012"></a>SRC-012 | **A source hit a problem Kestrel did not expect.** Something unexpected stopped the check of this source. | Do nothing. Kestrel tries again on the next check. If it keeps happening, use Show details when you ask for help. |
| <a id="src-013"></a>SRC-013 | **A search has no job boards left.** This search named only a board that Kestrel does not search, so it was turned off. | Open the search and choose Use Kestrel's default boards. |
| <a id="src-014"></a>SRC-014 | **No posting could be saved.** Kestrel read the postings from this source but could not save any of them. | Do nothing. Kestrel tries again on the next check. If it keeps happening, use Show details when you ask for help. |

## Runs and scoring (RUN)

| Code | What happened | What to do |
|---|---|---|
| <a id="run-001"></a>RUN-001 | **The run did not run.** No search could run, so the run ended without checking any source. | Do nothing. Nothing was lost and the searches run again. Choose Run now to try sooner. |
| <a id="run-002"></a>RUN-002 | **Kestrel closed before the run ended.** Kestrel was closed or stopped while this run was still going. | Do nothing. Nothing was lost. Choose Run now to start a new one. |
| <a id="run-003"></a>RUN-003 | **A search was cut off.** Kestrel was closed while this search was still going, so it did not finish. | Do nothing. The search runs again on the next run. |

## Importing files (IMP)

| Code | What happened | What to do |
|---|---|---|
| <a id="imp-001"></a>IMP-001 | **File type not supported.** Kestrel cannot read this type of file. | Save the file as PDF, DOCX or plain text, then import that copy. |
| <a id="imp-002"></a>IMP-002 | **File too large.** The file is over the 10 MB Kestrel reads for an import. | Save a copy without images or extra pages, then import that. |
| <a id="imp-003"></a>IMP-003 | **No text in the file.** The file has no text Kestrel can read. A scanned page is a picture, not text. | Import a copy with selectable text, or paste the text instead. |
| <a id="imp-004"></a>IMP-004 | **File could not be read.** Kestrel could not read this file. | Open the file to check it is complete, save a new copy, then import that. |
| <a id="imp-005"></a>IMP-005 | **Import did not pass its check.** What Kestrel read from the file did not pass its own check, so nothing was saved. | Try the import again. If it fails again, add the text by hand on Documents. |
| <a id="imp-006"></a>IMP-006 | **Unknown track.** The import named a track Kestrel does not have, so nothing was imported. | Choose one of the tracks the page offers, then import again. |
| <a id="imp-007"></a>IMP-007 | **Proof points not saved.** The resume was saved, but its proof points could not be added to your profile. | Add the proof points on the Profile page. |
| <a id="imp-008"></a>IMP-008 | **Profile file not usable.** The profile file is not one Kestrel can read, so your current profile stays in place. | Fix the line the message names, or export the profile from Kestrel again, then import it. |
| <a id="imp-009"></a>IMP-009 | **Spreadsheet not readable.** Kestrel could not read this spreadsheet. | Save it as a CSV file, then import that. |
| <a id="imp-010"></a>IMP-010 | **Connections file not readable.** The file is not a connections export Kestrel can read. | Export your connections again and import the CSV file you get. |
| <a id="imp-011"></a>IMP-011 | **Photo not kept.** Kestrel could not keep that photo. | Use a PNG, JPG, WebP or GIF picture smaller than the size the page shows. |

## Other devices and access (NET)

| Code | What happened | What to do |
|---|---|---|
| <a id="net-001"></a>NET-001 | **Only this computer can do that.** Another device asked Kestrel for something only the computer running Kestrel may do, so nothing was changed. | Do it on the computer where Kestrel runs. |
| <a id="net-002"></a>NET-002 | **No access key is set up yet.** A phone, another computer or the browser extension tried to connect, but Kestrel has no access key yet, so it said no. | On the computer running Kestrel, open Settings, LAN and make a key. Then enter it on the other device or in the extension's options. |
| <a id="net-003"></a>NET-003 | **The access key is missing or wrong.** A phone, another computer or the browser extension connected without Kestrel's access key, or with an old one, so Kestrel said no. | Copy the key from Settings, LAN on the computer running Kestrel and enter it again. |
| <a id="net-004"></a>NET-004 | **Another website was stopped.** A page from another website tried to make Kestrel change something, so Kestrel refused. Nothing was changed. | If you did not expect this, close that page and use Kestrel from its own window. |
| <a id="net-005"></a>NET-005 | **The request could not be read.** A request to Kestrel's API was not in a form Kestrel reads, so nothing was done. | Check the request against the API guide and send it again. |
| <a id="net-006"></a>NET-006 | **A value was not accepted.** A request to Kestrel's API had a value Kestrel does not take, or left out one it needs, so nothing was saved. | Use a value the API guide lists, then send it again. |
| <a id="net-007"></a>NET-007 | **There was nothing to add.** A request to add a role had no link and no page text, so nothing was added. | Send the role's link or the text of its page. |
| <a id="net-008"></a>NET-008 | **Not found.** The role or item a request asked for is not in Kestrel. | Check the number. The item may have been removed. |
| <a id="net-009"></a>NET-009 | **This source does not allow sharing.** The posting comes from a source whose terms do not allow passing it on, so Kestrel kept it out of the answer. | Open the role in Kestrel itself. |
| <a id="net-010"></a>NET-010 | **LinkedIn pages are not read.** Kestrel does not read LinkedIn pages, so the role was not added. | Copy the posting's text and paste it into Kestrel. |
| <a id="net-011"></a>NET-011 | **The role already has a description.** The browser extension tried to add a description to a role that already has one, so nothing was changed. | Open the role in Kestrel to see its description. |
| <a id="net-012"></a>NET-012 | **The page looks like a check page.** The page the extension read looks like a website's security check, not a job posting, so nothing was saved. | Finish the check in your browser, open the posting, then try again. |
| <a id="net-013"></a>NET-013 | **The page has too little text.** The page the extension read had too little text to be a job posting, so nothing was saved. | Open the full posting page, then try again. |
| <a id="net-014"></a>NET-014 | **The role is hidden.** The extension tried to mark a role as applied while the role is hidden in Kestrel. | Put the role back in Kestrel, then try again. |
| <a id="net-015"></a>NET-015 | **That change is not available.** Kestrel could not make that change to the role as it stands now, so nothing changed. | Read the message with the code, then make the change in Kestrel. |
| <a id="net-016"></a>NET-016 | **The change was not recorded.** Kestrel could not save the change. | Try again in Kestrel itself. |
| <a id="net-017"></a>NET-017 | **Your settings file was not changed.** Kestrel could not change your settings file safely, so it left the file as it was. | Close and reopen Kestrel, then try again. If it keeps happening, save diagnostics from Settings and report it. |

## The MCP server (MCP)

| Code | What happened | What to do |
|---|---|---|
| <a id="mcp-001"></a>MCP-001 | **Not found.** An MCP tool asked for a role, application or organization that is not in Kestrel. | Check the number. The item may have been removed. |
| <a id="mcp-002"></a>MCP-002 | **This source does not allow sharing.** An MCP tool asked for a posting from a source whose terms do not allow passing it on, so Kestrel kept it back. | Open the role in Kestrel itself. |
| <a id="mcp-003"></a>MCP-003 | **There was nothing to add.** An MCP tool asked Kestrel to add a role with no link and no page text. | Give the tool the role's link or the text of its page. |
| <a id="mcp-004"></a>MCP-004 | **No search by that name.** An MCP tool named a search that Kestrel does not have. | Use the search's name as it appears on Sources. |
| <a id="mcp-005"></a>MCP-005 | **That search cannot be run.** An MCP tool asked Kestrel to run a hand-added search, and those have nothing to read. | Add roles to it by pasting them, or pick another search. |
| <a id="mcp-006"></a>MCP-006 | **Not a status for this application.** An MCP tool asked for a status that this kind of application does not have, so nothing changed. | Use one of the statuses the application shows in Kestrel. |
| <a id="mcp-007"></a>MCP-007 | **No access key is set up yet.** Another device tried to use Kestrel's MCP server, but Kestrel has no access key yet, so it said no. | On the computer running Kestrel, open Settings, LAN and make a key, then add it to the MCP client. |
| <a id="mcp-008"></a>MCP-008 | **The access key is missing or wrong.** Another device used Kestrel's MCP server without the access key, or with an old one, so Kestrel said no. | Copy the key from Settings, LAN and enter it in the MCP client again. |

## Updates (UPD)

| Code | What happened | What to do |
|---|---|---|
| <a id="upd-001"></a>UPD-001 | **Kestrel could not check for updates.** Kestrel could not reach its website, or could not read what it sent back, to see if a new version is out. | Check your internet connection. Kestrel tries again later, or choose Check now. |

## Health checks (CHK)

| Code | What happened | What to do |
|---|---|---|
| <a id="chk-001"></a>CHK-001 | **Python is the wrong version.** Kestrel's check found a Python version it does not support. | Install the Python version the check names, then run the check again. |
| <a id="chk-002"></a>CHK-002 | **The uv tool was not found.** The check could not find the tool Kestrel uses to install its parts. | Install uv from its own website, then run the check again. |
| <a id="chk-003"></a>CHK-003 | **A settings or rules file is not valid.** The check could not read one of Kestrel's settings or rules files. | Fix the line the check names, or restore the file from a backup, then run the check again. |
| <a id="chk-004"></a>CHK-004 | **Your profile is missing or incomplete.** The check could not find a finished profile. | Open Profile and fill in the missing parts, then run the check again. |
| <a id="chk-005"></a>CHK-005 | **The AI engine is not running.** The check could not reach the AI engine on this computer. | Start Ollama, then run the check again. |
| <a id="chk-006"></a>CHK-006 | **A model is not downloaded.** The check found a model that Kestrel needs but this computer does not have. | Open Models and download the missing model, then run the check again. |
| <a id="chk-007"></a>CHK-007 | **A model has too little room to read.** A model is set up to read less text than a step needs, so long postings would be cut short. | Open Models and choose Fix it, or pick a model with more room. |
| <a id="chk-008"></a>CHK-008 | **A model failed the room-to-read test.** A model did not find a word hidden near the end of a long posting, so long postings may be cut short. | Open Models and choose Fix it, then run the check again. |
| <a id="chk-009"></a>CHK-009 | **A model does not turn thinking off.** A model keeps thinking before it answers, which slows every role. | Open Models and choose Fix it, or pick a different model. |
| <a id="chk-010"></a>CHK-010 | **A model does not answer in the right format.** A model did not return data in the shape Kestrel needs. | Open Models and choose Fix it, or pick a different model. |
| <a id="chk-011"></a>CHK-011 | **No browser was found for PDFs.** The check could not find a browser that Kestrel can use to make PDFs. | Install Microsoft Edge or Google Chrome, then run the check again. |
| <a id="chk-012"></a>CHK-012 | **The connector port is in use.** Another program is using the port that Kestrel's AI connector wants. | Close the other program, or change the connector port in Kestrel's settings. |
| <a id="chk-013"></a>CHK-013 | **An Ollama setting could be better.** An Ollama setting is not what Kestrel works best with, which can slow scoring. | Follow the suggestion beside the check, then restart Ollama. |
| <a id="chk-014"></a>CHK-014 | **The AI address is not on this computer.** Kestrel is set to use an AI engine that is not on this computer. | Open Models and point Kestrel back at the engine on this computer. |
| <a id="chk-015"></a>CHK-015 | **Ollama listens beyond this computer.** Ollama accepts connections from other computers, not only this one. | Set Ollama to listen only on this computer, then restart it. |
| <a id="chk-016"></a>CHK-016 | **A cloud-hosted model is installed.** Ollama has a model that runs on someone else's computer, not yours. | Remove that model in Ollama, or keep it if you chose it on purpose. |
| <a id="chk-017"></a>CHK-017 | **Ollama made a connection you did not expect.** During the check, Ollama connected to something besides this computer. | Open the details of the check to see what it was. Turn off Ollama's cloud features if you did not choose them. |
| <a id="chk-018"></a>CHK-018 | **A model is not one Kestrel tested.** A model on this computer differs from the version Kestrel tested. | Download the model again from Models, or keep it if you chose it on purpose. |
| <a id="chk-019"></a>CHK-019 | **No contact is set for reading job sites.** The contact line Kestrel sends to the sites it reads is still a placeholder. | Add your real contact email to the contact line in Kestrel's settings, then run the check again. |
| <a id="chk-020"></a>CHK-020 | **A company page did not look as expected.** The check read a company page and found it laid out differently than Kestrel expects. | Check that source on Sources, or remove it and add it again. |
| <a id="chk-021"></a>CHK-021 | **Your data could not be fully checked.** The check could not confirm that Kestrel's data is up to date. | Close and reopen Kestrel. If it keeps happening, make a backup in Settings before anything else. |
| <a id="chk-022"></a>CHK-022 | **An online model is not set up fully.** The check found an online model choice that is missing a setting or a key. | Open Models and finish setting up the online model, or switch back to this computer. |
| <a id="chk-023"></a>CHK-023 | **The search model is not ready.** The model Kestrel uses to compare roles is not set up or is not available. | Follow the suggestion beside the check, then run it again. |
| <a id="chk-024"></a>CHK-024 | **Your saved settings could not be read.** The check could not read the settings you changed in the app, so it used the defaults. | Close and reopen Kestrel. Make a backup in Settings if it keeps happening. |
| <a id="chk-025"></a>CHK-025 | **Model tests were skipped during a run.** The check skipped its model tests because a run is in progress. | Run the check again when the run has finished. |
| <a id="chk-026"></a>CHK-026 | **A model may be too large for this computer.** The largest model a profile uses may not fit in this computer's memory, so it could run slowly or fail to load. | Follow the suggestion beside the check: pick a smaller model or a lighter profile. |
| <a id="chk-027"></a>CHK-027 | **The check could not run.** The check could not finish, so it does not say whether anything is wrong. | Run the check again. If it keeps happening, use Show details when you ask for help. |
| <a id="chk-028"></a>CHK-028 | **A model has not been built.** Kestrel's version of a model has not been built on this computer yet. | Open Models and choose Fix it, or download and build the missing model. |
| <a id="chk-029"></a>CHK-029 | **Your profile file could not be read.** Kestrel found your profile file but could not read it, so roles are scored against an empty profile. | Open Profile and choose Start fresh. Your old file is kept. |
| <a id="chk-030"></a>CHK-030 | **A browser path you set points at nothing.** A browser location you set does not exist, so Kestrel ignores it and tries the usual browsers. | Fix the browser location in Kestrel's settings, or remove it. |
| <a id="chk-031"></a>CHK-031 | **Your data needs updating.** Kestrel's data is not at the version this app expects. | Close and reopen Kestrel so it can update the data. If it says the data is from a newer version, install the newest Kestrel. |

## Anything else (APP)

| Code | What happened | What to do |
|---|---|---|
| <a id="app-001"></a>APP-001 | **Something went wrong on this page.** Kestrel could not load a page because of a problem it did not expect. | Choose Try again. If it keeps happening, choose Show details and include those details when you ask for help. |
| <a id="app-002"></a>APP-002 | **An action did not go through.** Kestrel could not finish what you asked, and nothing changed. The answer did not say why. | Try again. If it keeps happening, save diagnostics from Settings and report it. |
| <a id="app-003"></a>APP-003 | **This role is not in Kestrel.** A page was opened for a role Kestrel does not have. It may have been removed, or the link may be out of date. | Choose Back to Pipeline to see the roles Kestrel has. |
