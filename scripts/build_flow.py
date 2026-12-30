"""Writes app/static/docs/how-it-works.html, the flow chart of the whole app.

    python scripts/build_flow.py            # the page the app and the site serve

Edit the charts here, never the HTML, and regenerate the PDF from the HTML.
Every rule and number is the code's: app/sync.py (trips, gaps, charges),
app/api/routes.py (live, alerts, capacity), app/static/app.js (Auto Spot),
scripts/setup/ev (the server's own upkeep).
"""
from __future__ import annotations

import sys
from pathlib import Path

OUT = Path(__file__).resolve().parent.parent / "app" / "static" / "docs" / "how-it-works.html"


def step(*texts: str) -> str:
    """Boxes one after another."""
    return "".join(f'<li class="s">{t}</li>' for t in texts)


def ask(question: str, then: str, word: str = "Yes", other: str = "No") -> str:
    """A question: to the right when it holds, else down to the next."""
    return (f'<li class="q"><div class="d">{question}</div><div class="y"><i>{word}</i>'
            f'<div>{then}</div></div><span class="n">{other}</span></li>')


def end(text: str) -> str:
    return f'<li class="e">{text}</li>'


def then(title: str) -> str:
    """A second chart in the same section, starting afresh."""
    return f'</ol><h3>{title}</h3><ol class="f">'


def chart(key: str, title: str, lead: str, *rows: str, note: str = "") -> str:
    foot = f'<p class="note">{note}</p>' if note else ""
    return (f'<section id="{key}"><h2>{title}</h2><p>{lead}</p>'
            f'<ol class="f">{"".join(rows)}</ol>{foot}</section>')


CHARTS = [
    ("data", "From car to app", chart(
        "data", "From the car to the app",
        "The car sends a reading only when something changes. Parked and asleep, it sends nothing.",
        step("<b>The car sends</b> speed, distance, battery energy, gear, doors, place and more, "
             "from every second to every few minutes while they change",
             "<b>The receiver</b> on your Google VM accepts only a connection that proves it is a Tesla"),
        '<li class="two"><div><b>Fast lane</b>About every second, kept in memory only. '
        'Feeds the Live page.</div><div><b>Stored lane</b>A batch every 5 seconds. '
        'Feeds trips, charges and alerts.</div></li>',
        ask("Is the app away, for an update or a restart?",
            "Batches wait on the server's disk and are sent, oldest first, when it is back"),
        step("Readings are put in order by <b>the car's own time</b>, not when they arrived. "
             "What the car saved up without signal still lands in the right trip"),
        end("Each reading then goes through the charts below"))),
    ("trip", "Trips", chart(
        "trip", "When a trip starts and ends",
        "A trip ends at the moment you stopped or got out, never at the moment the app noticed.",
        ask("Is the car moving, with a real distance reading?", "<b>The trip starts</b>"),
        end("Still parked"),
        then("While on the trip, at every reading"),
        ask("Did the car power down?", "Ends at that reading"),
        ask("In P, and did the driver get out?", "Ends when they got out, once the car has stood for 3 minutes"),
        ask("In P with the driver still in the seat?", "Still the same trip: waiting counts. Ends after 90 minutes at most"),
        ask("Did the car go silent?", "Last heard at walking pace or less: ends after 3 minutes. "
            "Last heard moving: 10 minutes, as it may be a tunnel"),
        end("Still on the trip. A stop in D, however long, is part of it"),
        then("Once it has ended"),
        ask("Is the trip under 0.3 km?", "Dropped"),
        end("<b>Saved</b>, and shown under Recent Trips"))),
    ("gap", "Missing km", chart(
        "gap", "Who drove the missing metres",
        "In a car park with no signal, the last metres go unseen. When the next trip starts further on "
        "than the last one ended, this decides which trip gets the difference.",
        ask("Is the gap over 0.6 km?", "Left as unaccounted distance. Nothing is guessed"),
        ask("Did the last trip end normally, with signal?", "All to the <b>next</b> trip: pulling out of the bay"),
        ask("Did late readings arrive within 15 minutes?", "To the <b>last</b> trip, as measured"),
        ask("Did the car give its distance while standing in the bay?", "Split exactly there: arrival before it, departure after it"),
        ask("Was it seen resting at the distance the trip ended on?", "The trip had really ended: all to the <b>next</b> one"),
        ask("Did it end at a saved place whose ramp the app has learned?", "That place's usual arrival distance to the <b>last</b> trip, the rest to the next"),
        end("0.05 km to the next trip (at most half the gap), the rest to the last one"),
        note="Added distance gets energy too: a departure at its own Wh/km, an unseen arrival at the trip's "
             "Wh/km or 200, whichever is higher, for the crawl down the ramp.")),
    ("energy", "Energy and cost", chart(
        "energy", "Energy, Wh/km and cost of a trip",
        "Trip energy is the car's own battery reading at the start, less the one at the end.",
        step("Battery energy at the start − at the end = <b>trip kWh</b>"),
        ask("Did the Live page watch at least 80% of the drive, and do its distance and energy agree with this?",
            "Use Live's figure: it adds up the power every second"),
        step("kWh ÷ km = <b>Wh/km</b>. Waiting and air-conditioning are included",
             "The car's % at the start − at the end = <b>battery used</b>, when it fits the kWh; "
             "otherwise kWh ÷ battery size"),
        ask("Was the charge that filled the battery free?", "That energy costs nothing"),
        end("kWh × the price of the charge it came from = <b>cost</b>"))),
    ("charge", "Charging", chart(
        "charge", "Charging: AC or DC, and the price",
        "The car's own words are checked against its own figures, because it names some AC chargers like a Supercharger.",
        step("The battery gains energy while the car stands still: <b>a charge starts</b>, and any open trip ends",
             "It ends when the car says so, or after 10 minutes of silence"),
        ask("Over 22 kW, or faster on average than the car's AC charger can go?", "<b>DC</b>"),
        ask("Did the car's AC meter rise along with the battery?", "<b>AC</b>"),
        end("What the car says it is"),
        then("The price"),
        ask("Did you enter the billed kWh from a receipt?", "Priced on the receipt"),
        ask("A Tesla destination charger?", "Free"),
        ask("At Home or Office?", "Your Home or Office rate"),
        end("Your public rate. On DC, the loss learned from your receipts is added"),
        note="You can change any single charge. Every trip it powered is priced again.")),
    ("park", "Parked", chart(
        "park", "Parked drain and the battery's real size",
        "Drain is measured with the same battery reading as trips, so trips and parking add up to the whole.",
        step("The gap between two trips"),
        ask("Shorter than 3 minutes, or was there a charge in it?", "Not counted as parking"),
        ask("Does the battery seem to gain energy, or drain faster than 1.5 kW?", "Rejected as a bad reading"),
        step("Energy at the end of one trip − at the start of the next = <b>parked drain</b>"),
        end("Trips + parking = <b>battery used since charge</b>"),
        note="Battery size comes from the first of these that is available: readings you add from the car's screen, "
             "then at least 4 large charges, then the factory figure less wear. "
             "<b>Charge by</b> is the day you should reach 20%, from what this car usually uses on each day of the week.")),
    ("live", "Live page", chart(
        "live", "The Live page",
        "Drawn from the fast lane. Each question here is asked on its own, all the time.",
        step("Battery voltage × current = <b>power</b>, added up every second into energy and cost"),
        ask("No reading for over 10 seconds?", "The gap is filled from the battery's own drop when the car is heard again. After 5 seconds the speed is already grey, with a notice"),
        ask("Has the car sent this drive's first figures?", "Wh/km and energy are this drive's own. Until then Wh/km shows a dash"),
        ask("Has this drive passed 2 km, at 60 Wh/km or more?",
            "Range left = energy ÷ this drive's Wh/km. Before that, and on a long descent, the car's rated range"),
        ask("Is the car navigating?", "Its route, arrival time and battery on arrival are drawn on the map"),
        ask("Did you brake or change gear while the screen was dim?", "The screen wakes"),
        step("Parked: Wh/km moves to its final figure in about 10 seconds"),
        end("The drive is closed and compared with the saved trip"))),
    ("spot", "Parking photo", chart(
        "spot", "Auto Spot, the parking photo",
        "Only with the Live page open and the phone sideways in its mount.",
        ask("Did the car itself say P?", "Camera opens after <b>3 seconds</b>. Photo once the view ahead is sharp, 2 to 8 seconds more"),
        ask("Is the car still heard, in D?", "No photo: a light or a queue"),
        step("The car has gone quiet: is this a car park, or a weak spot on the road?"),
        ask("Close to Home, a usual spot or your destination?", "Camera opens after 30 seconds"),
        ask("Was it last heard standing still in D?", "No camera: a light or a queue"),
        ask("Does the phone have no signal too, or a GPS fix so poor there must be a roof?",
            "Camera opens after 30 seconds"),
        end("It is the road: no camera"),
        then("Once that camera is open, it watches the view"),
        ask("Is the phone lifted out, the app left, or Take now tapped?", "Photo now. When lifted out, it uses the view from 2 seconds earlier"),
        ask("Does the view move again?", "The wait starts again", other="No, for 20 seconds"),
        end("<b>Photo</b>, kept with the place and the trip. The last 30 are kept"),
        then("Saving it"),
        step("The photo is kept on the phone at once, then sent to your server"),
        ask("No answer within 2 seconds?", "It stays on the phone and is sent once there is signal"),
        end("The newest one stays on the phone as well, so it shows with no signal"),
        note="Drive on within 10 minutes and the photo is removed: it was only a short stop.")),
    ("alert", "Alerts", chart(
        "alert", "Alerts",
        "Sent to your phone, or to Telegram once you connect it in Settings. Each question is asked on its own.",
        ask("A door or window opened while the car reads locked?",
            "Waits 90 seconds, then alerts, unless an unlock, a drive or a charge explains it"),
        ask("Did the Sentry alarm go off?", "Alert at once"),
        ask("Has Sentry noticed something near the car for 40 seconds?", "Alert"),
        ask("Battery at your low limit, or Sentry over its share?", "Alert once; the battery one is ready again 5 points higher. You choose both limits in Settings"),
        ask("Does the car warn about a tyre, or is one tyre losing air against the other three?", "Alert, naming the tyre"),
        ask("Is charging about 10 minutes from done?", "Alert, so you can move the car. Never from 11 pm to 7 am"),
        ask("Is new car software ready to install?", "Alert once for each version"),
        ask("Has the car's data stopped when it should not?", "Alert: the 30-minute check found it"),
        end("Nothing to say"))),
    ("server", "Your server (VM)", chart(
        "server", "How your server, the Google VM, looks after itself",
        "The VM is a small computer at Google that is always on. It runs the receiver, the app, the database and "
        "the web server, and does all of this without you.",
        step("<b>Every 30 minutes</b> a check closes trips the car went quiet on and looks at the data stream",
             "<b>Every night</b> the trips are copied, and the last 7 copies are kept on the server",
             "When Ubuntu asks for a restart after its own updates, the server restarts itself at night, not during a drive",
             "<b>Every morning</b> the trends are checked: efficiency, battery range, services due, drain while parked"),
        ask("Is there a new version? (looked for 4 times a day)", "It is built first, then swapped in, never during a drive. Meanwhile the app shows its last figures. "
            "If the new version does not answer, the old one comes back"),
        step("<b>Buttons on the app's first page</b>: Update now, Restart app, Restart server. The VM looks for a tap every minute, and asks first during a drive"),
        ask("Is a new security certificate signed by someone the car does not know yet?", "The car is sent its settings again"),
        end("Carries on"))),
    ("weak", "Weak signal", chart(
        "weak", "When the signal is weak",
        "A signal too weak to answer does not fail, it hangs. So the phone keeps a copy of the app and of the last figures.",
        ask("Does your server answer within a few seconds?", "Its answer is shown, and a copy is kept on the phone"),
        step("The phone's copy opens instead, with the date of its figures"),
        step("It asks again every 30 seconds"),
        end("The figures refresh by themselves once the signal is back"),
        note="The same happens while your server restarts for an update.")),
]

OVERVIEW = """<figure><svg viewBox="0 0 360 424" role="img" aria-label="The car sends readings to the receiver on your own server, which passes them to the app. The app keeps them in its database and shows them on your phone. Tesla is asked only for sign-in and a check every 30 minutes.">
<defs><marker id="a" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse"><path d="M0 0 10 5 0 10z" fill="var(--line2)"/></marker></defs>
<g font-size="13" text-anchor="middle" fill="var(--ink)">
<rect x="8" y="8" width="232" height="50" rx="10" fill="var(--car)"/><text x="124" y="30" font-weight="700" fill="#fff">Your car</text><text x="124" y="47" fill="#fff">sends when something changes</text>
<rect x="8" y="104" width="232" height="224" rx="14" fill="var(--band)" stroke="var(--line)"/><text x="20" y="124" font-weight="700" text-anchor="start">Your Google VM</text>
<rect x="24" y="134" width="200" height="44" rx="8" fill="var(--box)" stroke="var(--line)"/><text x="124" y="153" font-weight="600">Receiver</text><text x="124" y="169" fill="var(--soft)">checks it is a Tesla</text>
<rect x="24" y="204" width="200" height="44" rx="8" fill="var(--box)" stroke="var(--line)"/><text x="124" y="223" font-weight="600">EV Analyzer</text><text x="124" y="239" fill="var(--soft)">trips, charges, cost, alerts</text>
<rect x="24" y="274" width="200" height="44" rx="8" fill="var(--box)" stroke="var(--line)"/><text x="124" y="293" font-weight="600">Your database</text><text x="124" y="309" fill="var(--soft)">copied every night</text>
<rect x="24" y="368" width="200" height="48" rx="10" fill="var(--phone)"/><text x="124" y="389" font-weight="700" fill="#04222a">Your phone</text><text x="124" y="406" fill="#04222a">dashboard and Live page</text>
<rect x="268" y="200" width="84" height="52" rx="8" fill="none" stroke="var(--line2)" stroke-dasharray="4 3"/><text x="310" y="222" font-weight="600">Tesla</text><text x="310" y="239" fill="var(--soft)">account</text></g>
<g stroke="var(--line2)" stroke-width="2" fill="none" marker-end="url(#a)"><path d="M160 58V130"/><path d="M124 178V200"/><path d="M124 248V270" marker-start="url(#a)"/><path d="M224 236H250V392H228"/><path d="M224 218H264" marker-start="url(#a)"/></g>
<g font-size="12" fill="var(--soft)"><text x="170" y="84">over a secure line</text><text x="132" y="195">live + batches</text><text x="258" y="272">sign-in, and a</text><text x="258" y="287">30-min check</text><text x="258" y="350">live, every</text><text x="258" y="365">second</text></g>
</svg><figcaption>Everything between the car and your phone runs on one server that is yours: a small VM (virtual machine) at Google Cloud.</figcaption></figure>"""

# How the accounts, names and keys hang together on the one-server setup.
LINKS = """<section class="wide" id="links"><h2>What belongs to what</h2>
<p>Three accounts (Cloudflare, Google and Tesla), one server and one key pair. The key is what makes the car trust your server.</p>
<div class="pair"><figure><svg viewBox="0 0 360 520" role="img" aria-label="GitHub gives the server its new versions. Cloudflare points your two web names at the server. The server holds the app, the database, the receiver, the private key and the certificate. It signs in to Tesla and sends the car its signed settings through Tesla. The car sends readings to the receiver. You open the app on your phone with a passcode, and approve the public key for the car once in the Tesla app.">
<g font-size="12.5" text-anchor="middle" fill="var(--ink)">
<rect x="8" y="8" width="164" height="50" rx="9" fill="var(--box)" stroke="var(--line)"/><text x="90" y="29" font-weight="700">GitHub</text><text x="90" y="46" fill="var(--soft)">the app's code</text>
<rect x="188" y="8" width="164" height="50" rx="9" fill="var(--box)" stroke="var(--line)"/><text x="270" y="29" font-weight="700">Cloudflare</text><text x="270" y="46" fill="var(--soft)">your web name</text>
<rect x="8" y="118" width="344" height="198" rx="14" fill="var(--bg)" stroke="var(--line2)" stroke-width="1.5"/><text x="20" y="139" text-anchor="start" font-weight="700">Google VM: your server</text>
<rect x="20" y="150" width="156" height="46" rx="8" fill="var(--band)"/><text x="98" y="169" font-weight="600">EV Analyzer</text><text x="98" y="186" fill="var(--soft)">and your trips</text>
<rect x="184" y="150" width="156" height="46" rx="8" fill="var(--band)"/><text x="262" y="169" font-weight="600">Receiver</text><text x="262" y="186" fill="var(--soft)">takes the car's data</text>
<rect x="20" y="204" width="156" height="46" rx="8" fill="var(--ask)" stroke="var(--askl)" stroke-width="1.5"/><text x="98" y="223" font-weight="700">Private key</text><text x="98" y="240">never leaves here</text>
<rect x="184" y="204" width="156" height="46" rx="8" fill="var(--band)"/><text x="262" y="223" font-weight="600">Certificate</text><text x="262" y="240" fill="var(--soft)">renews by itself</text>
<rect x="20" y="258" width="320" height="46" rx="8" fill="var(--band)"/><text x="180" y="277" font-weight="600">Passcode and SYNC_KEY</text><text x="180" y="294" fill="var(--soft)">you to the app, receiver to the app</text>
<rect x="8" y="404" width="104" height="52" rx="9" fill="var(--car)"/><text x="60" y="425" font-weight="700" fill="#fff">Your car</text><text x="60" y="443" fill="#fff">public key</text>
<rect x="128" y="404" width="104" height="52" rx="9" fill="var(--box)" stroke="var(--line)"/><text x="180" y="425" font-weight="700">Tesla</text><text x="180" y="443" fill="var(--soft)">developer app</text>
<rect x="248" y="404" width="104" height="52" rx="9" fill="var(--phone)"/><text x="300" y="425" font-weight="700" fill="#04222a">Your phone</text><text x="300" y="443" fill="#04222a">Tesla app</text></g>
<g stroke="var(--line2)" stroke-width="2" fill="none" marker-end="url(#a)"><path d="M90 58V114"/><path d="M270 58V114"/><path d="M40 404V320"/><path d="M160 316V400" marker-start="url(#a)"/><path d="M286 404V320"/><path d="M300 456V488H60V460" stroke="var(--askl)"/><path d="M128 430H116"/></g>
<g font-size="12" fill="var(--soft)"><text x="98" y="82">new version,</text><text x="98" y="97">4 times a day</text><text x="278" y="82">both names</text><text x="278" y="97">point here</text><text x="48" y="357">readings</text><text x="168" y="342">sign-in, and the</text><text x="168" y="357">car's settings,</text><text x="168" y="372">signed by the key</text><text x="294" y="382">passcode</text><text x="180" y="508" text-anchor="middle" fill="var(--ink)">you approve the public key, once</text></g>
</svg><figcaption>Blue marks the key: the private half stays on the server, the public half goes into the car.</figcaption></figure>
<div><table class="stack"><thead><tr><th>Part</th><th>What it does</th><th>If it is lost</th></tr></thead><tbody>
<tr><td>Web name</td><td>The address of the app, and with <b>telemetry.</b> in front, of the receiver. Tesla ties the key to it</td><td>Let it lapse and the setup must be done again. Keep renewal on</td></tr>
<tr><td>Google VM (your server)</td><td>Holds the app, your trips and the private key</td><td>Trips are only as safe as your last <b>Export all data</b></td></tr>
<tr><td>Key pair</td><td>Private half signs the car's settings. Public half is shown at your web name for Tesla, and stored in the car</td><td>A new pair is made, and you approve it in the Tesla app again</td></tr>
<tr><td>Tesla developer app</td><td>Its Client ID and Secret let your app sign in to your Tesla account</td><td>Make a new one and enter its codes</td></tr>
<tr><td>Certificate</td><td>Proves to the car and your phone that they reached the right server</td><td>Made again by itself</td></tr>
<tr><td>Passcode, SYNC_KEY</td><td>Passcode opens the app for you. SYNC_KEY lets the receiver hand data to the app</td><td>Set again on the server</td></tr>
<tr><td>GitHub</td><td>The app's code only. No trips, no keys, no passwords</td><td>The app keeps running, without updates</td></tr>
</tbody></table><p class="note"><b>Not needed on one server:</b> Render (the app is on the server), Supabase (so is the database) and cron-job.org (the server checks every 30 minutes by itself).</p></div></div></section>"""

# The same parts as LINKS, in the order things pass between them. The numbers
# are also on that drawing (NUMBERS).
WALK = [
    ("Once, when you set it up", [
        ("Cloudflare", "Google VM", "Your web name, and the same name with <b>telemetry.</b> in front, point at the VM's address.",
         "nobody can find your server"),
        ("Google VM", "itself", "It makes a <b>key pair</b> and a certificate. The private key stays here. The public key is shown at your web name.",
         "there is nothing for the car to trust"),
        ("Google VM", "Tesla", "Your app introduces itself with the <b>Client ID and Secret</b>. Tesla reads the public key at your web name and ties the two together.",
         "Tesla does not know your app"),
        ("Your phone", "Tesla", "You <b>sign in</b> and allow the app to read your car.",
         "the app may not ask Tesla about your car"),
        ("Your phone", "Your car", "In the Tesla app you approve the <b>public key</b>, once. The car stores it.",
         "the car refuses your settings"),
        ("Google VM", "Your car", "The VM signs the settings with the <b>private key</b>, and Tesla passes them on. The car checks them with the public key it stored. "
         "They say what to send, how often, and where: your telemetry name.",
         "the car never starts sending"),
    ]),
    ("On every drive", [
        ("Your car", "Receiver", "The car looks up the telemetry name, checks the <b>certificate</b>, and sends its <b>readings</b> straight to the VM. They do not go through Tesla's website or GitHub.",
         "no Live page and no trips"),
        ("Receiver", "EV Analyzer", "The readings are handed over with the <b>SYNC_KEY</b>: every second for Live, and in batches for trips.",
         "the app does not accept them"),
        ("EV Analyzer", "Database", "Readings become <b>trips, charges, cost and alerts</b>, and are saved on the VM.",
         "nothing is remembered"),
        ("EV Analyzer", "Your phone", "You open your web name with the <b>passcode</b> and see the dashboard and Live.",
         "nobody can look in, you included"),
    ]),
    ("By itself, in the background", [
        ("GitHub", "Google VM", "A <b>new version</b> of the app, if there is one. The VM looks 4 times a day, and never swaps it during a drive. Only code comes in; no trips go out.",
         "the app stays as it is"),
        ("Google VM", "Tesla", "Every 30 minutes the VM <b>checks</b> that the car's data has not stopped, and closes trips the car went quiet on.",
         "a silent car goes unnoticed"),
    ]),
]


def walk() -> str:
    out, n = "", 0
    for title, rows in WALK:
        items = ""
        for a, b, what, without in rows:
            n += 1
            to = "" if b == "itself" else f'<i aria-label="to">→</i><b>{b}</b>'
            items += (f'<li><span class="nr">{n}</span><div><p class="hop"><b>{a}</b>{to}</p><p>{what}</p>'
                      f'<p class="wo">Without it: {without}.</p></div></li>')
        out += f'<div><h3>{title}</h3><ol class="walk">{items}</ol></div>'
    return ('<section class="wide" id="steps"><h2>From one part to the next</h2>'
            "<p>The same parts, in the order things pass between them. The numbers match the drawing above.</p>"
            f'<div class="walks">{out}</div></section>')


# Where each number sits on the LINKS drawing.
NUMBERS = {1: (252, 90), 2: (20, 204), 3: (142, 332), 4: (142, 351), 5: (180, 488), 6: (142, 370), 7: (30, 362),
           8: (180, 173), 9: (20, 150), 10: (322, 352), 11: (72, 90), 12: (142, 389)}


def links() -> str:
    marks = "".join(f'<g><circle cx="{x}" cy="{y}" r="9.5" fill="var(--num)"/><text x="{x}" y="{y + 4}" fill="var(--numt)">{n}</text></g>'
                    for n, (x, y) in NUMBERS.items())
    return LINKS.replace("</svg>", f'<g class="nb" font-size="11.5" font-weight="700" text-anchor="middle">{marks}</g></svg>', 1)


CSS = """
:root{color-scheme:light dark;--bg:light-dark(#fff,#0b0f14);--ink:light-dark(#14202b,#e6ebf0);--soft:light-dark(#53626f,#a3b1be);--line:light-dark(#cfd9e1,#2b3743);--line2:light-dark(#6d7f8e,#7f92a3);--band:light-dark(#eef4f7,#111922);--box:light-dark(#fff,#18222d);--ask:light-dark(#d9f3f8,#0d3642);--askl:light-dark(#0c8aa3,#22b8d3);--end:light-dark(#dff3e4,#123a26);--endl:light-dark(#2b8a4b,#3fb870);--car:#d3232a;--num:light-dark(#14202b,#f5c542);--numt:light-dark(#fff,#14202b);--phone:#3fd0e6}
:root[data-theme=light]{color-scheme:light}:root[data-theme=dark]{color-scheme:dark}
*{box-sizing:border-box;min-width:0}html{scroll-padding-top:16px}
body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.5 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;overflow-x:clip;-webkit-text-size-adjust:100%}
main{max-width:1160px;margin:0 auto;padding-block:28px 48px;padding-left:max(5vw,16px,env(safe-area-inset-left,0px));padding-right:max(5vw,16px,env(safe-area-inset-right,0px))}
h1{font-size:clamp(32px,6vw,48px);line-height:1.05;margin:0 0 12px;letter-spacing:-.02em}h2{font-size:24px;line-height:1.2;margin:0 0 6px}h3{font-size:16px;margin:22px 0 10px}p{margin:0 0 14px;max-width:62ch}
.top{display:grid;gap:28px;align-items:center}figure{margin:0}svg{display:block;width:100%;max-width:440px;height:auto;margin:0 auto}figcaption,.note{color:var(--soft);font-size:14.5px}figcaption{text-align:center;margin-top:8px}
nav{display:flex;flex-wrap:wrap;gap:8px;margin-top:18px}nav a,.pdf{display:inline-flex;align-items:center;min-height:44px;padding:0 14px;border-radius:10px;background:var(--band);color:var(--ink);text-decoration:none;font-weight:600;font-size:15px}
.pdf{background:var(--car);color:#fff}a:focus-visible{outline:3px solid var(--askl);outline-offset:2px}
.key{display:flex;flex-wrap:wrap;gap:8px 18px;margin:28px 0 0;font-size:14.5px;color:var(--soft)}.key span::before{content:"";display:inline-block;width:14px;height:14px;border-radius:4px;margin-right:7px;vertical-align:-2px;background:var(--box);border:1.5px solid var(--line2)}.key .k2::before{background:var(--ask);border-color:var(--askl)}.key .k3::before{background:var(--end);border-color:var(--endl)}
.all{display:grid;gap:24px;margin-top:20px}section{background:var(--band);border-radius:18px;padding:22px 18px}
.f{list-style:none;margin:0 0 12px;padding:0}.f>li{position:relative;padding-bottom:30px}.f>li:last-child{padding-bottom:0}
.f>li:not(:last-child)::after{content:"";position:absolute;left:24%;bottom:4px;height:22px;border-left:2px solid var(--line2)}
.f>li:not(:last-child)::before{content:"";position:absolute;left:calc(24% - 4px);bottom:3px;border:5px solid transparent;border-top:7px solid var(--line2);border-bottom:0}
.s,.e,.d,.y>div,.two>div{font-size:15px;line-height:1.4}
.s{--c:var(--box);--l:var(--line2)}.e{--c:var(--end);--l:var(--endl)}
li.s,li.e{border:0;background:linear-gradient(var(--c),var(--c)) 0 0/100% calc(100% - 28px) no-repeat;padding:11px 14px 39px!important;border-radius:10px}
li.e{background:var(--end);padding:11px 14px!important;border:1.5px solid var(--endl)}
li.q{display:grid;grid-template-columns:minmax(0,1fr) 46px minmax(0,1fr);align-items:center}
.d{background:var(--ask);border:1.5px solid var(--askl);border-radius:10px;padding:11px 13px;font-weight:600}
.y{display:contents}.y i{font-style:normal;font-size:13px;text-align:center;color:var(--soft);border-bottom:2px solid var(--line2);position:relative;align-self:center;margin-top:-20px;padding-bottom:1px}.y i::after{content:"";position:absolute;right:-1px;bottom:-6px;border:5px solid transparent;border-left:7px solid var(--line2);border-right:0}
.y>div{background:var(--box);border-radius:10px;padding:11px 13px}
.n{position:absolute;left:calc(24% + 11px);bottom:4px;font-size:13px;line-height:20px;color:var(--soft)}
.two{display:grid;grid-template-columns:1fr 1fr;gap:10px}.two>div{background:var(--box);border-radius:10px;padding:11px 13px}.two b{display:block}
.walks{display:grid;gap:8px 28px}.walk{list-style:none;margin:0;padding:0}.walk li{display:grid;grid-template-columns:30px minmax(0,1fr);gap:12px;padding:0 0 18px;position:relative}
.walk li:not(:last-child)::before{content:"";position:absolute;left:14px;top:32px;bottom:2px;border-left:2px solid var(--line)}.nr{width:30px;height:30px;border-radius:50%;display:grid;place-items:center;background:var(--num);color:var(--numt);font-weight:700;font-size:15px}
.walk p{margin:0 0 4px;font-size:15px}.walk .hop{display:flex;flex-wrap:wrap;gap:6px;align-items:center;min-height:30px}.hop b{background:var(--box);border:1px solid var(--line);border-radius:8px;padding:2px 10px}.hop i{font-style:normal;color:var(--soft)}.walk .wo{color:var(--soft);font-size:14px}
.note{margin:0}.wide{margin-top:20px}.pair{display:grid;gap:22px}table{border-collapse:collapse;width:100%;font-size:15px;margin-bottom:14px}th,td{text-align:left;vertical-align:top;padding:9px 10px;border-bottom:1px solid var(--line)}th{color:var(--soft);font-weight:600}td:first-child{font-weight:700}
@media(max-width:700px){.stack thead{display:none}.stack tr{display:block;padding:10px 0;border-bottom:1px solid var(--line)}.stack td{display:block;border:0;padding:2px 0}.stack td:last-child::before{content:"If lost: ";color:var(--soft);font-weight:600}}
@media(min-width:900px){.walks{grid-template-columns:1fr 1fr}.walks>div:first-child{grid-row:span 2}.pair{grid-template-columns:minmax(0,5fr) minmax(0,7fr);align-items:center}}
@media(min-width:900px){.top{grid-template-columns:1fr 1fr}.all{grid-template-columns:1fr 1fr;align-items:start}.col{display:grid;gap:24px}section{padding:26px 24px}}
@media(max-width:899px){.col{display:contents}}
@media(max-width:899px){.all section{order:var(--o)}}
@media print{:root{color-scheme:light}main{padding:0;max-width:none}.pdf,nav{display:none}body{font-size:11pt}.top,.pair{grid-template-columns:1fr 1fr}table{font-size:9.5pt}.walks{grid-template-columns:1fr 1fr}.walks>div:first-child{grid-row:span 2}.walk p{font-size:10pt}.walk .wo{font-size:9.5pt}.walk li{padding-bottom:12px}td,th{padding:5px 6px}.wide{margin-bottom:14px}main{zoom:.8}.all{display:flex;flex-direction:column;gap:14px}.col{display:contents}.all section{order:var(--o)}section{break-inside:avoid;padding:14px 16px}*{-webkit-print-color-adjust:exact;print-color-adjust:exact}h1{font-size:28pt}h2{font-size:15pt}h3{font-size:11pt;margin:12px 0 6px}.s,.e,.d,.y>div,.two>div{font-size:10pt}.f>li{padding-bottom:24px}li.s{padding-bottom:33px!important;background-size:100% calc(100% - 24px)}.f>li:not(:last-child)::after{height:17px}}
"""


def body(pdf: bool) -> str:
    sections = [c[2].replace("<section ", f'<section style="--o:{i}" ', 1) for i, c in enumerate(CHARTS)]
    nav = '<a href="#links">What belongs to what</a><a href="#steps">Step by step</a>' + "".join(f'<a href="#{k}">{name}</a>' for k, name, _ in CHARTS)
    link = ('<p><a class="pdf" href="how-it-works.pdf" download="EV Analyzer - How it works.pdf">Download as PDF</a></p>'
            if pdf else "")
    return (f'<main><div class="top"><div><h1>How EV Analyzer works</h1>'
            f'<p>Your car reports what it does, second by second. These charts show how that becomes trips, '
            f'energy, cost, alerts and a photo of your parking bay.</p>{link}<nav aria-label="Charts">{nav}</nav></div>'
            f'{OVERVIEW}</div>{links()}{walk()}<div class="key"><span>What happens</span><span class="k2">A question</span>'
            f'<span class="k3">Where it ends</span></div><div class="all"><div class="col">{"".join(sections[::2])}</div>'
            f'<div class="col">{"".join(sections[1::2])}</div></div></main>')


HEAD = f"<title>How EV Analyzer works</title><style>{CSS}</style>"
PAGE = ('<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<!-- Written by scripts/build_flow.py: change it there. -->'
        '<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">'
        f"{HEAD}</head><body>{body(True)}</body></html>\n")

if __name__ == "__main__":
    OUT.write_text(PAGE, encoding="utf-8")
    if len(sys.argv) > 1:   # the same page without its own document tags, for hosting elsewhere
        meta = ('<meta name="claude:viewport-fit-sides" content="cover"><meta name="claude:search" content="Flow chart of the '
                'whole EV Analyzer app: how car readings become trips, energy, cost, charges, parked drain, alerts and '
                'parking photos. Decision charts to read from top to bottom; process flow, algorithm, logic diagram.">')
        Path(sys.argv[1]).write_text(HEAD.replace("</title>", "</title>" + meta, 1) + body(False), encoding="utf-8")
