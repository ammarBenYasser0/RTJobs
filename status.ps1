param()

# Move to the script's directory so docker compose finds the yaml file
Set-Location -Path $PSScriptRoot

Write-Host "=== RTJobs Status ===" -ForegroundColor Cyan
Write-Host ""

Write-Host "[1/3] Scraper Runs (Last 24 Hours):" -ForegroundColor Yellow

$script1 = @'
import sqlite3
import urllib.parse
from datetime import datetime, timedelta

try:
    from core.labels import format_label
except ImportError:
    LINKEDIN_GEO_MAP = {
        '106155005': 'Egypt',
        '100459316': 'Saudi Arabia',
        '91000007': 'EMEA',
        '102713980': 'United Arab Emirates',
        '103644278': 'United States',
        '102890719': 'Netherlands',
        '101165590': 'United Kingdom',
        '101282230': 'Germany',
    }

    def format_label(source: str, url: str, query_name: str = "") -> str:
        source_map = {
            'linkedin': 'LinkedIn',
            'wuzzuf': 'Wuzzuf',
            'indeed': 'Indeed',
            'workable': 'Workable',
            'tanqeeb': 'Tanqeeb',
            'naukrigulf': 'NaukriGulf',
        }
        source_name = source_map.get(source.lower(), source.title())
        if query_name and str(query_name).strip():
            return str(query_name).strip()
        if not url:
            return source_name
        try:
            parsed = urllib.parse.urlparse(url)
            params = urllib.parse.parse_qs(parsed.query)
            loc = None
            if 'location' in params and params['location'][0].strip():
                loc = params['location'][0].strip()
            elif 'geoId' in params and params['geoId'][0].strip():
                geo_id = params['geoId'][0].strip()
                loc = LINKEDIN_GEO_MAP.get(geo_id, geo_id)
            elif 'l' in params and params['l'][0].strip():
                loc = params['l'][0].strip()
            elif parsed.netloc.startswith(('sa.', 'saudi.')):
                loc = 'Saudi Arabia'
            elif parsed.netloc.startswith(('eg.', 'egypt.')):
                loc = 'Egypt'
            elif 'workable.com' in parsed.netloc:
                parts = [p for p in parsed.path.split('/') if p]
                if len(parts) >= 2 and parts[0] == 'search':
                    loc = parts[1].replace('-', ' ').title()

            kw = None
            if 'keywords' in params and params['keywords'][0].strip():
                kw = params['keywords'][0].strip()
            elif 'q' in params and params['q'][0].strip():
                kw = params['q'][0].strip()

            details = []
            if loc:
                if loc.lower() == 'emea':
                    details.append('EMEA')
                elif loc.lower() == 'uae':
                    details.append('UAE')
                elif loc.lower() == 'usa':
                    details.append('USA')
                else:
                    details.append(loc.title())
            if kw and not loc:
                clean_kw = kw.replace('developer', '').replace('Developer', '').strip()
                details.append(clean_kw.title() if clean_kw else kw.title())

            if details:
                return f"{source_name} ({', '.join(details)})"
            return source_name
        except Exception:
            return source.capitalize()

def format_time(ts_str: str) -> str:
    if not ts_str:
        return "-"
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(ts_str, fmt).strftime("%Y-%m-%d %I:%M:%S %p")
        except (ValueError, TypeError):
            pass
    return ts_str

try:
    c = sqlite3.connect('/data/rtjobs.db')
    c.row_factory = sqlite3.Row
    try:
        c.execute("ALTER TABLE runs ADD COLUMN url TEXT")
    except Exception:
        pass
    try:
        c.execute("ALTER TABLE runs ADD COLUMN query_name TEXT")
    except Exception:
        pass

    cutoff = (datetime.now() - timedelta(hours=24)).strftime('%Y-%m-%d %H:%M:%S')

    runs = c.execute(
        'SELECT source, url, query_name, status, jobs_found, error, started_at, finished_at '
        'FROM runs WHERE started_at >= ? ORDER BY id DESC LIMIT 50',
        (cutoff,)
    ).fetchall()

    if not runs:
        runs = c.execute(
            'SELECT source, url, query_name, status, jobs_found, error, started_at, finished_at '
            'FROM runs ORDER BY id DESC LIMIT 50'
        ).fetchall()
        if runs:
            print('(No runs in last 24h — showing latest 50 runs)')

    rows = []
    for r in runs:
        q_name = r['query_name'] if 'query_name' in r.keys() and r['query_name'] else ''
        label = format_label(r['source'], r['url'], query_name=q_name)
        status = str(r['status'] or '-')
        jobs = str(r['jobs_found'] if r['jobs_found'] is not None else 0)
        started_time = format_time(r['started_at'])
        error_msg = str(r['error']) if r['error'] else '-'
        rows.append((label, status, jobs, started_time, error_msg))

    w_target = max([len("TARGET / QUERY"), 30] + [len(row[0]) for row in rows])
    w_status = max([len("STATUS"), 10] + [len(row[1]) for row in rows])
    w_jobs = max([len("JOBS"), 5] + [len(row[2]) for row in rows])
    w_started = max([len("STARTED"), 23] + [len(row[3]) for row in rows])

    header = f'{"TARGET / QUERY":<{w_target}} | {"STATUS":<{w_status}} | {"JOBS":<{w_jobs}} | {"STARTED":<{w_started}} | ERROR'
    print(header)
    print("-" * len(header))
    for row in rows:
        print(f'{row[0]:<{w_target}} | {row[1]:<{w_status}} | {row[2]:<{w_jobs}} | {row[3]:<{w_started}} | {row[4]}')
except Exception as e:
    print(f'Error reading DB runs: {e}')
'@

$script1 | docker compose run -T --quiet --rm scraper python

Write-Host ""
Write-Host "[2/3] Jobs Found & Notified per Platform (Today & Total):" -ForegroundColor Yellow

$script2 = @'
import sqlite3
from datetime import datetime

try:
    c = sqlite3.connect('/data/rtjobs.db')
    cutoff = datetime.now().strftime('%Y-%m-%d 00:00:00')

    totals = dict(c.execute('SELECT source, count(*) FROM jobs GROUP BY source').fetchall())
    recent = dict(c.execute('SELECT source, count(*) FROM jobs WHERE scraped_at >= ? GROUP BY source', (cutoff,)).fetchall())

    all_sources = sorted(set(totals.keys()) | set(recent.keys()))
    if all_sources:
        for s in all_sources:
            rec_count = recent.get(s, 0)
            tot_count = totals.get(s, 0)
            print(f'- {s}: {rec_count} new today ({tot_count} total stored)')
    else:
        print('No jobs found in database yet.')
except Exception as e:
    print(f'Error reading DB jobs: {e}')
'@

$script2 | docker compose run -T --quiet --rm scraper python

Write-Host ""
Write-Host "[3/3] Checking Container Health:" -ForegroundColor Yellow
docker ps --format "table {{.Names}}`t{{.Status}}`t{{.RunningFor}}" | Select-String -Pattern "rtjobs|ofelia|NAMES"
Write-Host ""
Write-Host "Tip: Run 'docker logs --tail 50 rtjobs' to see the raw application logs." -ForegroundColor Green

