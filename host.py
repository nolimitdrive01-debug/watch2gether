import eventlet
from eventlet import wsgi
eventlet.monkey_patch()
import random
from urllib.parse import unquote, urlparse, parse_qs, urljoin
import yt_dlp
from flask import Flask, render_template_string, request, Response, redirect, url_for,render_template,jsonify
from flask_socketio import SocketIO, emit, join_room, leave_room
import requests
import re
import uuid
import json
import time

import ast
from datetime import datetime
import threading


app = Flask(__name__)
socketio = SocketIO(app, cors_allowed_origins="*", async_mode='threading', ping_timeout=10, ping_interval=5)

# Store active sessions
sessions = {}
# Store user connections per session with their session mapping
session_users = {}
# Store user to session mapping for faster lookup
user_sessions = {}


class WatchSession:
    def __init__(self, session_id, m3u8_url=None,direct_stream=None ,subtitle_url=None, headers={},available_qualities=None):
        self.session_id = session_id
        self.m3u8_url = m3u8_url
        self.direct_stream=direct_stream
        self.subtitle_url = subtitle_url
        self.created_at = datetime.now()
        available_qualities = available_qualities
        self.is_playing = False
        self.current_time = 0.0
        self.current_quality = -1  # -1 for auto
        self.last_update = time.time()
        self.last_action_user = None  # Track who made the last action
        self.host_id = None
        self.headers = headers
        self.qualities = []
        self.segment_count = 0
        self.total_duration = 0
        self._lock = threading.Lock()
        self.type = None
    def update_playback_state(self, is_playing, current_time, user_id, force_sync=False):
        """Update playback state and notify other users with enhanced precision"""
        with self._lock:
            current_timestamp = time.time()

            print(
                f"WatchSession.update_playback_state: is_playing={is_playing}, current_time={current_time}, user_id={user_id}, force_sync={force_sync}")

            # Calculate differences
            time_diff = abs(self.current_time - current_time)
            state_changed = self.is_playing != is_playing

            # More sensitive sync thresholds for better responsiveness
            time_changed = time_diff > 0.3  # Reduced from 0.5 to 0.3 seconds

            # Always sync state changes immediately, even if time hasn't changed much
            if not state_changed and not time_changed and not force_sync:
                print(f"No significant change, skipping update")
                return False

            # Update session state
            old_playing = self.is_playing
            self.is_playing = is_playing
            self.current_time = current_time
            self.last_update = current_timestamp
            self.last_action_user = user_id

            print(
                f"State change - Playing: {old_playing} -> {is_playing}, Time: {self.current_time:.2f} -> {current_time:.2f}")

            # Emit with high priority for state changes
            priority = "high" if state_changed else "normal"

            sync_data = {
                'is_playing': is_playing,
                'current_time': current_time,
                'timestamp': current_timestamp,
                'from_user': user_id,
                'priority': priority,
                'force_sync': force_sync or state_changed
            }

            print(f"Emitting playback_update to room {self.session_id}, priority: {priority}")
            print(f"Users in room {self.session_id}: {session_users.get(self.session_id, set())}")

            # Emit immediately without any delays
            socketio.emit('playback_update', sync_data, room=self.session_id, skip_sid=user_id)

            print(f"Emitted playback_update event to room {self.session_id}")
            return True

    def sync_user(self, user_id):
        """Sync a user to the current playback state with precise timing"""
        with self._lock:
            # Calculate current time with drift compensation
            time_drift = time.time() - self.last_update
            adjusted_time = self.current_time

            # If playing, add the time that has passed since last update
            if self.is_playing and time_drift > 0:
                adjusted_time += time_drift

            return {
                'is_playing': self.is_playing,
                'current_time': adjusted_time,
                'timestamp': time.time(),
                'qualities': self.qualities,
                'segment_count': self.segment_count,
                'total_duration': self.total_duration,
                'force_sync': True
            }



def get_site_essential_headers():
    """Get essential headers required for site access"""
    return {
        "Origin": "https://streameeeeee.site",  # Essential for access
        "Sec-Fetch-Site": "cross-site",  # Essential for access
        "Sec-Fetch-Mode": "cors",  # Essential for access
        "Sec-Fetch-Dest": "empty",  # Essential for access
        "Referer": "https://streameeeeee.site/",  # Essential for access
        "Accept": "*/*",  # Keep consistent
    }


def get_random_user_headers():
    """Get randomized user-identifying headers only"""
    chrome_versions = ["139.0.0.0", "138.0.0.0", "137.0.0.0", "136.0.0.0", "135.0.0.0"]
    edge_versions = ["139.0.0.0", "138.0.0.0", "137.0.0.0", "136.0.0.0"]

    base_chrome = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{} Safari/537.36"
    base_edge = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{} Safari/537.36 Edg/{}"

    user_agents = [
        base_edge.format(random.choice(chrome_versions), random.choice(edge_versions)),
        base_chrome.format(random.choice(chrome_versions)),
    ]

    selected_chrome_version = random.choice(chrome_versions).split('.')[0]
    selected_edge_version = random.choice(edge_versions).split('.')[0]

    sec_ch_ua_options = [
        f"\"Not;A=Brand\";v=\"99\", \"Microsoft Edge\";v=\"{selected_edge_version}\", \"Chromium\";v=\"{selected_edge_version}\"",
        f"\"Not A(Brand\";v=\"99\", \"Google Chrome\";v=\"{selected_chrome_version}\", \"Chromium\";v=\"{selected_chrome_version}\"",
    ]

    return {
        "sec-ch-ua-platform": random.choice(["\"Windows\"", "\"macOS\"", "\"Linux\""]),
        "User-Agent": random.choice(user_agents),
        "sec-ch-ua": random.choice(sec_ch_ua_options),
        "sec-ch-ua-mobile": "?0",
        "Accept-Encoding": random.choice(["gzip, deflate, br, zstd", "gzip, deflate, br"]),
        "Accept-Language": random.choice(["en-US,en;q=0.9,ar;q=0.8", "en-US,en;q=0.9", "en-GB,en;q=0.9"]),
    }


def merge_headers(user_headers, site_headers):
    """Merge user headers with site essential headers, site headers take precedence"""
    merged = user_headers.copy()
    merged.update(site_headers)  # Site headers override user headers
    return merged



def proxy_stream(stream_url, content_type,range_header=None):
    """Generic stream proxy function"""
    range_header = range_header if range_header else request.headers.get('Range')

    headers = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36',
        'Referer': 'https://www.youtube.com/',
        'Accept': '*/*',
        'Accept-Language': 'en-US,en;q=0.9',
        'Connection': 'keep-alive',
    }

    if range_header:
        headers['Range'] = range_header

    try:
        response = requests.get(stream_url, headers=headers, stream=True, timeout=30)

        if response.status_code not in [200, 206]:
            print(f"Unexpected status code: {response.status_code}")
            return f"Stream error: {response.status_code}", response.status_code

        def generate():
            try:
                for chunk in response.iter_content(chunk_size=8192):
                    if chunk:
                        yield chunk
            except Exception as e:
                print(f"Error streaming chunk: {e}")

        response_headers = {
            'Accept-Ranges': 'bytes',
            'Access-Control-Allow-Origin': '*',
            'Access-Control-Allow-Headers': 'Range, Content-Type',
            'Access-Control-Allow-Methods': 'GET, HEAD, OPTIONS',
            'Content-Type': content_type,
        }

        # Copy important headers
        for header in ['Content-Length', 'Content-Range', 'Last-Modified']:
            if header in response.headers:
                response_headers[header] = response.headers[header]

        return Response(
            generate(),
            status=response.status_code,
            headers=response_headers
        )

    except Exception as e:
        print(f"Error proxying stream: {e}")
        return f"Proxy error: {str(e)}", 500

def get_user_session(user_id):
    """Get session ID for a user quickly"""
    return user_sessions.get(user_id)


def add_user_to_session(user_id, session_id):
    """Add user to session with proper mapping"""
    if session_id not in session_users:
        session_users[session_id] = set()

    session_users[session_id].add(user_id)
    user_sessions[user_id] = session_id
    print(f"Added user {user_id} to session {session_id}")


def remove_user_from_session(user_id):
    """Remove user from their session"""
    session_id = user_sessions.get(user_id)
    if session_id:
        session_users.get(session_id, set()).discard(user_id)
        del user_sessions[user_id]
        print(f"Removed user {user_id} from session {session_id}")
        return session_id
    return None


def process_m3u8_link(link):
    """Extract the actual M3U8 URL from proxy links"""
    decoded_url = unquote(link)

    if 'url=' in decoded_url:
        parsed = urlparse(decoded_url)
        query_params = parse_qs(parsed.query)

        if 'url' in query_params:
            actual_m3u8_url = query_params['url'][0]
            return actual_m3u8_url

    return decoded_url


def parse_m3u8_content(content, base_url):
    """Parse M3U8 content and extract segment information"""
    lines = content.strip().split('\n')
    segments = []
    current_duration = 0
    total_duration = 0

    for i, line in enumerate(lines):
        line = line.strip()

        if line.startswith('#EXTINF:'):
            duration_match = re.search(r'#EXTINF:([\d.]+)', line)
            if duration_match:
                current_duration = float(duration_match.group(1))
                total_duration += current_duration

        elif line and not line.startswith('#'):
            if not line.startswith('http'):
                segment_url = urljoin(base_url, line)
            else:
                segment_url = line

            segments.append({
                'filename': line,
                'url': segment_url,
                'duration': current_duration
            })
            current_duration = 0

    return segments, total_duration


def get_stream_info(m3u8_url, headers={}):
    """Get stream information including qualities"""
    try:
        resp = requests.get(m3u8_url, timeout=10, headers=headers)
        resp.raise_for_status()
        content = resp.text.splitlines()

        qualities = []
        variant_urls = []

        for i, line in enumerate(content):
            if line.startswith("#EXT-X-STREAM-INF"):
                quality_info = {}

                if "RESOLUTION=" in line:
                    res = line.split("RESOLUTION=")[1].split(",")[0]
                    quality_info['resolution'] = res
                    height = int(res.split('x')[1]) if 'x' in res else 0
                    quality_info['height'] = height

                if "BANDWIDTH=" in line:
                    bandwidth = line.split("BANDWIDTH=")[1].split(",")[0]
                    quality_info['bandwidth'] = int(bandwidth)

                variant_url = content[i + 1].strip()
                if not variant_url.startswith("http"):
                    variant_url = urljoin(m3u8_url, variant_url)

                quality_info['url'] = variant_url
                qualities.append(quality_info)
                variant_urls.append((quality_info, variant_url))

        qualities.sort(key=lambda x: x.get('height', 0), reverse=True)

        if not qualities:
            if any(line.startswith("#EXTINF:") for line in content):
                best_quality = {'url': m3u8_url, 'resolution': 'Unknown', 'height': 0}
                qualities = [best_quality]
            else:
                raise Exception("No stream variants found in the playlist.")

        best_quality = None
        for quality in qualities:
            if quality.get('height') == 720:
                best_quality = quality
                break

        if not best_quality and qualities:
            best_quality = qualities[0]

        variant_url = best_quality['url']
        if variant_url != m3u8_url:
            resp = requests.get(variant_url, timeout=10, headers=headers)
            resp.raise_for_status()
            playlist_content = resp.text
        else:
            playlist_content = resp.text

        segments, total_duration = parse_m3u8_content(playlist_content, variant_url)

        if not segments:
            raise Exception("No TS segments found in the playlist.")

        return {
            'qualities': qualities,
            'segments': segments,
            'segment_count': len(segments),
            'total_duration': total_duration
        }

    except Exception as e:
        raise Exception(f"Error processing stream: {str(e)}")



@app.route("/", methods=["GET", "POST"])
def index():
    return render_template('home.html')

@app.route("/create")
def create_form():
    return render_template('create_session_m3u8.html', error=None, success=None)
@app.route("/direct_stream")
def create_form_direct_stream():
    return render_template('create_direct_stream.html', error=None, success=None)

@app.route("/youtube_sync")
def youtube_sync():
    return render_template('create_youtube_sync.html', error=None, success=None)

@app.route("/create_session", methods=["POST"])
def create_session():
    m3u8_url = request.form.get("m3u8_url")
    subtitle_url = request.form.get("subtitle_url")
    string_header = request.form.get("optional_headers")
    optional_headers = {}

    try:
        if string_header and string_header.strip():
            optional_headers = ast.literal_eval(string_header)
    except:
        print("Failed to parse optional headers, using empty dict")

    if not m3u8_url:
        return render_template('create_session_m3u8.html',
                               error="M3U8 URL is required",
                               success=None)

    try:
        processed_url = process_m3u8_link(m3u8_url)
        stream_info = get_stream_info(processed_url, headers=optional_headers)

        session_id = str(uuid.uuid4())[:8]
        session = WatchSession(session_id= session_id, m3u8_url=processed_url, subtitle_url=subtitle_url, headers=optional_headers)
        session.type = 'm3u8'
        session.host_id = None

        session.qualities = stream_info['qualities']
        session.segment_count = stream_info['segment_count']
        session.total_duration = stream_info['total_duration']

        sessions[session_id] = session
        session_users[session_id] = set()

        return redirect(url_for('join_session', session_id=session_id))

    except Exception as e:
        return render_template('create_session_m3u8.html',
                               error=f"Error creating session: {str(e)}",
                               success=None)

@app.route("/create_session_direct_stream", methods=["POST"])
def create_session_direct_stream():
    direct_stream = request.form.get("direct_stream")


    if not direct_stream:
        return render_template('create_direct_stream.html',
                               error="Direct stream URL is required",
                               success=None)
    if not (direct_stream.startswith("http://") or direct_stream.startswith("https://")):
        return render_template('create_direct_stream.html',
                               error="Direct stream URL must start with http:// or https://",
                               success=None)

    try:
        session_id = str(uuid.uuid4())[:8]
        header = {
            "sec-ch-ua-platform": "\"Windows\"",
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/139.0.0.0 Safari/537.36 Edg/139.0.0.0",
            "sec-ch-ua": "\"Not;A=Brand\";v=\"99\", \"Microsoft Edge\";v=\"139\", \"Chromium\";v=\"139\"",
            "sec-ch-ua-mobile": "?0",
            "Accept": "*/*",
            "Origin": "https://streameeeeee.site",
            "Sec-Fetch-Site": "cross-site",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Dest": "empty",
            "Referer": "https://streameeeeee.site/",
            "Accept-Encoding": "gzip, deflate, br, zstd",
            "Accept-Language": "en-US,en;q=0.9,ar;q=0.8",
        }
        session = WatchSession(session_id= session_id, direct_stream=direct_stream, headers=header)
        session.type = 'direct_stream'
        session.host_id = None

        sessions[session_id] = session
        session_users[session_id] = set()

        return redirect(url_for('join_session', session_id=session_id))

    except Exception as e:
        return render_template('create_direct_stream.html',
                               error=f"Error creating session: {str(e)}",
                               success=None)

@app.route("/create_session_youtube_sync", methods=["POST"])
def create_session_youtube_sync():
    youtube_url = request.form.get("youtube_sync")


    if not youtube_url:
        return render_template('create_youtube_sync.html',
                               error="YouTube URL is required",
                               success=None)
    if not (youtube_url.startswith("http://") or youtube_url.startswith("https://")):
        return render_template('create_youtube_sync.html',
                               error="YouTube URL must start with http:// or https://",
                               success=None)

    try:
        session_id = str(uuid.uuid4())[:8]
        session = WatchSession(session_id= session_id, direct_stream=youtube_url)
        session.type = 'youtube_sync'
        session.host_id = None

        sessions[session_id] = session
        session_users[session_id] = set()

        return redirect(url_for('join_session', session_id=session_id))

    except Exception as e:
        return render_template('create_youtube_sync.html',
                               error=f"Error creating session: {str(e)}",
                               success=None)
@app.route("/join/<session_id>")
def join_session(session_id):
    if session_id not in sessions:
        return render_template('home.html',
                             error="Session not found",
                             success=None)

    session = sessions.get(session_id)
    is_host = session and session.host_id is not None
    if session:
        if session.type == 'm3u8':
            return render_template('watch_session_m3u8.html', session_id=session_id, error=None, success=None,is_host=is_host)
        elif session.type == 'direct_stream':
            return render_template('watch_session_direct_stream.html', session_id=session_id, error=None, success=None,is_host=is_host)
        elif session.type == 'youtube_sync':
            # Pass the YouTube URL to the template
            return render_template('watch_session_youtube_sync.html',
                                 session_id=session_id,
                                 error=None,
                                 success=None,
                                 is_host=is_host,
                                 youtube_url=session.direct_stream,
                                 sessions=sessions)
    return render_template('home.html',
                             error="Session not found",
                             success=None)



def is_absolute_url(url):
    """Check if a URL is absolute (has scheme and netloc)"""
    parsed = urlparse(url)
    return bool(parsed.scheme and parsed.netloc)


def resolve_url(base_url, target_url):
    """Resolve a URL that might be relative or absolute"""
    if is_absolute_url(target_url):
        return target_url
    else:
        return urljoin(base_url, target_url)


def extract_base_url(m3u8_url):
    """Extract base URL for relative path resolution"""
    return '/'.join(m3u8_url.split('/')[:-1]) + '/'


@app.route("/playlist.m3u8")
def serve_playlist():
    """Serve a modified M3U8 playlist with properly handled URLs"""
    session_id = request.args.get('session_id')

    if not session_id or session_id not in sessions:
        return "Invalid session", 400

    session = sessions[session_id]

    try:
        # Use session headers if available, otherwise use default headers
        headers = session.headers if session.headers else {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36',
            'Accept': '*/*',
            'Accept-Encoding': 'gzip, deflate',
            'Connection': 'keep-alive',
            'Referer': extract_base_url(session.m3u8_url)
        }

        # Get master playlist
        resp = requests.get(session.m3u8_url, timeout=10, headers=headers)
        resp.raise_for_status()
        content = resp.text.splitlines()

        # Parse qualities and determine playlist type
        qualities = []
        modified_content = []
        is_master_playlist = False

        for i, line in enumerate(content):
            line = line.strip()
            if line.startswith("#EXT-X-STREAM-INF"):
                is_master_playlist = True
                quality_info = {}

                if "RESOLUTION=" in line:
                    res = line.split("RESOLUTION=")[1].split(",")[0]
                    quality_info['resolution'] = res
                    height = int(res.split('x')[1]) if 'x' in res else 0
                    quality_info['height'] = height

                if "BANDWIDTH=" in line:
                    bandwidth = line.split("BANDWIDTH=")[1].split(",")[0]
                    quality_info['bandwidth'] = int(bandwidth)

                # Get the variant URL from the next line
                if i + 1 < len(content):
                    variant_url = content[i + 1].strip()
                    # Properly resolve URL (absolute or relative)
                    resolved_variant_url = resolve_url(session.m3u8_url, variant_url)
                    quality_info['url'] = resolved_variant_url
                    qualities.append(quality_info)

                    # Add the quality info line
                    modified_content.append(line)

                    # Create proxied variant URL using a hash of the original URL
                    # This helps us identify the original URL later
                    import hashlib
                    url_hash = hashlib.md5(resolved_variant_url.encode()).hexdigest()[:8]
                    proxied_variant_url = f"/variant_{url_hash}.m3u8?session_id={session_id}"

                    # Store the mapping for later retrieval
                    if not hasattr(session, 'url_mappings'):
                        session.url_mappings = {}
                    session.url_mappings[f"variant_{url_hash}.m3u8"] = resolved_variant_url

                    modified_content.append(proxied_variant_url)
                else:
                    modified_content.append(line)
            else:
                modified_content.append(line)

        # If this is a master playlist, return the modified version
        if is_master_playlist:
            qualities.sort(key=lambda x: x.get('height', 0), reverse=True)
            modified_master_playlist = '\n'.join(modified_content)

            return Response(
                modified_master_playlist,
                mimetype='application/vnd.apple.mpegurl',
                headers={
                    'Access-Control-Allow-Origin': '*',
                    'Access-Control-Allow-Methods': 'GET, OPTIONS',
                    'Cache-Control': 'no-cache, no-store, must-revalidate',
                    'Content-Type': 'application/vnd.apple.mpegurl; charset=utf-8'
                }
            )

        # If this is a media playlist (contains segments), proxy the segments
        else:
            modified_lines = []
            base_url = extract_base_url(session.m3u8_url)

            for line in content:
                line = line.strip()
                if line and not line.startswith('#'):
                    # This is a segment file - resolve and proxy it
                    segment_url = resolve_url(session.m3u8_url, line)

                    # Create proxied URL
                    proxied_url = f"/segment?url={requests.utils.quote(segment_url, safe='')}&session_id={session_id}"
                    modified_lines.append(proxied_url)
                else:
                    modified_lines.append(line)

            modified_playlist = '\n'.join(modified_lines)

            return Response(
                modified_playlist,
                mimetype='application/vnd.apple.mpegurl',
                headers={
                    'Access-Control-Allow-Origin': '*',
                    'Access-Control-Allow-Methods': 'GET, OPTIONS',
                    'Cache-Control': 'no-cache, no-store, must-revalidate',
                    'Content-Type': 'application/vnd.apple.mpegurl; charset=utf-8'
                }
            )

    except Exception as e:
        return f"Error generating playlist: {str(e)}", 500


@app.route("/direct_video_stream")
def serve_direct_stream():
    session_id = request.args.get('session_id')
    user_id = request.args.get('user_id', f'user_{random.randint(1000, 9999)}')
    user_headers_str = request.args.get('headers', '')

    if not session_id or session_id not in sessions:
        return "Invalid session", 400

    session = sessions[session_id]
    if not session.direct_stream:
        return "No direct stream for this session", 404

    # Parse user headers if provided
    user_headers = {}
    if user_headers_str:
        try:
            import json
            user_headers = json.loads(user_headers_str)
            print(f"Received user headers: {user_headers}")
        except Exception as e:
            print(f"Failed to parse user headers: {e}")
            user_headers = {}

    # Generate base headers with site essentials
    base_headers = get_site_essential_headers()

    # Merge user headers with site essentials (site essentials take precedence)
    headers = merge_headers(user_headers, base_headers)

    # Add range header if present
    range_header = request.headers.get('Range')
    if range_header:
        headers['Range'] = range_header

    # Add unique session identifier
    import hashlib
    session_hash = hashlib.md5(f"{session_id}{user_id}{time.time()}".encode()).hexdigest()[:8]
    headers['X-Session-ID'] = session_hash

    try:
        # Test connection with merged headers
        response = requests.head(session.direct_stream, timeout=5, headers=headers)
        print(f"Video source status for user {user_id}: {response.status_code}")

        if response.status_code == 503:
            # Retry with randomized user agent but keep site essentials
            print(f"503 detected for user {user_id}, rotating user identity...")
            headers = merge_headers(get_random_user_headers(), base_headers)
            if range_header:
                headers['Range'] = range_header
            headers['X-Session-ID'] = hashlib.md5(
                f"{session_id}{user_id}{time.time()}{random.randint(1, 1000)}".encode()).hexdigest()[:8]

            response = requests.head(session.direct_stream, timeout=5, headers=headers)
            print(f"Retry status for user {user_id}: {response.status_code}")

        if response.status_code not in [200, 206]:
            return f"Video source unavailable: {response.status_code}", 503

        # Stream with the merged headers
        resp = requests.get(session.direct_stream, headers=headers, stream=True, timeout=30)

        if resp.status_code not in [200, 206]:
            return f"Stream error: {resp.status_code}", resp.status_code

        def generate():
            try:
                for chunk in resp.iter_content(chunk_size=8192):
                    if chunk:
                        yield chunk
            except Exception as e:
                print(f"Error streaming chunk: {e}")
                return

        response_headers = {
            'Accept-Ranges': 'bytes',
            'Access-Control-Allow-Origin': '*',
            'Access-Control-Allow-Headers': 'Range, Content-Type',
            'Access-Control-Allow-Methods': 'GET, HEAD, OPTIONS',
            'Content-Type': 'video/mp4',
            'Cache-Control': 'no-cache',
        }

        # Forward important headers
        for header in ['Content-Length', 'Content-Range', 'Last-Modified']:
            if header in resp.headers:
                response_headers[header] = resp.headers[header]

        return Response(
            generate(),
            status=resp.status_code,
            headers=response_headers,
            direct_passthrough=True
        )

    except Exception as e:
        print(f"Error proxying stream for user {user_id}: {e}")
        return f"Stream error: {str(e)}", 500

@app.route("/status")
def youtube_info():
    session_id = request.args.get("session_id")
    if not session_id:
        return jsonify({"error": "Missing session_id"}), 400
    
    session = sessions.get(session_id)
    if not session:
        return jsonify({"error": "Session not found"}), 404
    
    if session.type != 'youtube_sync':
        return jsonify({"error": "Not a YouTube sync session"}), 400
    
    # Check if we already have qualities cached
    if hasattr(session, 'available_qualities') and session.available_qualities:
        return jsonify({
            'ready': True,
            'duration': getattr(session, 'video_duration', 0),
            'title': getattr(session, 'video_title', 'Unknown'),
            'qualities': session.available_qualities
        })
    
    ydl_opts = {
        'format': 'all',
        'noplaylist': True,
        'quiet': True,
        'no_warnings': True,
        'skip_download': True,
    }
    
    available_qualities = []
    video_info = None
    
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(session.direct_stream, download=False)
            video_info = info
            formats = info.get('formats', [])

            # Extract streams
            video_streams = []
            audio_list = []
            combined_streams = []

            for f in formats:
                if f.get('url'):
                    if f.get('vcodec') != 'none' and f.get('acodec') == 'none':
                        video_streams.append({
                            'format_id': f.get('format_id'),
                            'url': f.get('url'),
                            'height': f.get('height', 0),
                            'width': f.get('width', 0),
                            'quality_label': f"{f.get('height', '?')}p" if f.get('height') else 'Unknown'
                        })
                    elif f.get('acodec') != 'none' and f.get('vcodec') == 'none':
                        audio_list.append({
                            'format_id': f.get('format_id'),
                            'url': f.get('url'),
                            'abr': f.get('abr', 0),
                        })
                    elif f.get('vcodec') != 'none' and f.get('acodec') != 'none':
                        combined_streams.append({
                            'format_id': f.get('format_id'),
                            'url': f.get('url'),
                            'height': f.get('height', 0),
                            'quality_label': f"{f.get('height', '?')}p" if f.get('height') else 'Combined',
                        })

            # Select best audio stream
            audio_streams = []
            if audio_list:
                audio_streams = sorted(audio_list, key=lambda x: x.get('abr', 0), reverse=True)

            # Add combined streams first
            for stream in sorted(combined_streams, key=lambda x: x.get('height', 0), reverse=True):
                available_qualities.append({
                    'id': f"combined_{stream['format_id']}",
                    'label': f"{stream['quality_label']} (Combined)",
                    'height': stream.get('height', 0),
                    'type': 'combined',
                    'video_url': stream['url'],
                    'audio_url': None
                 })

            # Add separate streams
            for stream in sorted(video_streams, key=lambda x: x.get('height', 0), reverse=True):
                if stream['height'] >= 360:
                    best_audio = audio_streams[0] if audio_streams else None
                    available_qualities.append({
                        'id': f"dual_{stream['format_id']}",
                        'label': f"{stream['quality_label']} (Dual-Stream)",
                        'height': stream.get('height', 0),
                        'type': 'dual',
                        'video_url': stream['url'],
                        'audio_url': best_audio['url'] if best_audio else None
                    })

            print(f"Extracted {len(available_qualities)} quality options")
            for q in available_qualities:
                print(f"  - {q['label']} ({q['type']})")

            # Cache the results in the session
            session.available_qualities = available_qualities
            session.video_duration = video_info.get('duration', 0)
            session.video_title = video_info.get('title', 'Unknown')

    except Exception as e:
        print(f"Error extracting info: {e}")
        return jsonify({
            'ready': False,
            'duration': 0,
            'title': 'Error loading video',
            'qualities': []
        })

    ready = video_info is not None and len(available_qualities) > 0
    duration = video_info.get('duration', 0) if video_info else 0
    title = video_info.get('title', 'Unknown') if video_info else 'Loading...'
    qualities = available_qualities.copy() if available_qualities else []
    
    return jsonify({
        'ready': ready,
        'duration': duration,
        'title': title,
        'qualities': qualities
    })

@app.route('/current_time')
def get_current_time():
    session_id = request.args.get("session_id")
    if not session_id:
        return jsonify({"error": "Missing session_id"}), 400

    session = sessions.get(session_id)
    if not session:
        return jsonify({"error": "Session not found"}), 404

    current_time = getattr(session, 'current_time', 0)
    return current_time


@app.route('/stream/<quality_id>')
def stream_video(quality_id):
    session_id = request.args.get("session_id")
    if not session_id:
        return "Missing session_id", 400

    session = sessions.get(session_id)
    if not session:
        return "Session not found", 404

    if not hasattr(session, 'available_qualities') or not session.available_qualities:
        return "No qualities available for this session", 404

    quality = next((q for q in session.available_qualities if q['id'] == quality_id), None)
    if not quality:
        return "Quality not found", 404

    range_header = request.headers.get("Range")
    return proxy_stream(
        quality['video_url'],
        'video/mp4',
        range_header=range_header  # pass it through
    )


@app.route('/audio/<quality_id>')
def stream_audio(quality_id):
    """Stream audio for a specific quality"""
    session_id = request.args.get("session_id")
    if not session_id:
        return "Missing session_id", 400
    
    session = sessions.get(session_id)
    if not session:
        return "Session not found", 404
    
    if not hasattr(session, 'available_qualities') or not session.available_qualities:
        return "No qualities available for this session", 404
    
    quality = next((q for q in session.available_qualities if q['id'] == quality_id), None)
    if not quality or not quality.get('audio_url'):
        return "Audio stream not found", 404
    
    return proxy_stream(quality['audio_url'], 'audio/mp4')
@app.route("/youtube_proxy")
def youtube_proxy():
    url = request.args.get("url")
    if not url:
        return "Missing url", 400

    # If URL is relative, convert to absolute URL
    if url.startswith('/'):
        url = request.url_root.rstrip('/') + url

    headers = {
        "User-Agent": "Mozilla/5.0",
        "Range": request.headers.get("Range")  # forward Range
    }

    r = requests.get(url, stream=True, headers=headers)

    response = Response(r.iter_content(chunk_size=4096), status=r.status_code)
    response.headers["Content-Type"] = r.headers.get("Content-Type", "video/mp4")
    response.headers["Content-Length"] = r.headers.get("Content-Length", "")
    if "Content-Range" in r.headers:
        response.headers["Content-Range"] = r.headers["Content-Range"]
    response.headers["Accept-Ranges"] = "bytes"

    return response

@app.route("/segment")
def serve_segment():
    """Proxy TS segments with proper streaming and caching"""
    segment_url = request.args.get('url')
    session_id = request.args.get('session_id')

    if not segment_url or not session_id:
        return "Missing parameters", 400

    if session_id not in sessions:
        return "Invalid session", 400

    try:
        session = sessions.get(session_id)
        # Use session headers if available, otherwise use default headers
        headers = session.headers if session.headers else {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36',
            'Accept': '*/*',
            'Referer': extract_base_url(session.m3u8_url)
        }

        # The segment_url should already be properly resolved from the playlist processing
        resp = requests.get(segment_url, timeout=30, stream=True, headers=headers)
        resp.raise_for_status()

        content_length = resp.headers.get('content-length')

        response_headers = {
            'Access-Control-Allow-Origin': '*',
            'Access-Control-Allow-Methods': 'GET, HEAD, OPTIONS',
            'Access-Control-Allow-Headers': 'Range, Content-Length, Content-Range',
            'Accept-Ranges': 'bytes',
            'Cache-Control': 'public, max-age=31536000',
            'Content-Type': 'video/mp2t'
        }

        if content_length:
            response_headers['Content-Length'] = content_length

        def generate():
            try:
                for chunk in resp.iter_content(chunk_size=32768):
                    if chunk:
                        yield chunk
            except Exception as e:
                print(f"Error streaming segment: {e}")

        return Response(
            generate(),
            headers=response_headers,
            direct_passthrough=True
        )

    except Exception as e:
        print(f"Error serving segment {segment_url}: {str(e)}")
        return f"Error serving segment: {str(e)}", 500


@app.route("/<path:filename>")
def serve_variant_playlist(filename):
    """Serve variant playlists by looking up stored URL mappings"""
    session_id = request.args.get('session_id')

    if not session_id or session_id not in sessions:
        return "Invalid session", 400

    session = sessions[session_id]

    try:
        # Look up the original URL from our stored mappings
        if hasattr(session, 'url_mappings') and filename in session.url_mappings:
            variant_url = session.url_mappings[filename]
        else:
            # Fallback: try to construct URL (for backwards compatibility)
            if filename.startswith('http://') or filename.startswith('https://'):
                variant_url = filename
            else:
                variant_url = resolve_url(session.m3u8_url, filename)

        print(f"Serving variant playlist: {filename} -> {variant_url}")

        # Use session headers if available, otherwise use default headers
        headers = session.headers if session.headers else {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36',
            'Accept': '*/*',
            'Referer': extract_base_url(session.m3u8_url)
        }

        resp = requests.get(variant_url, timeout=10, headers=headers)
        resp.raise_for_status()
        playlist_content = resp.text

        # Modify the playlist to use proxied TS URLs
        lines = playlist_content.strip().split('\n')
        modified_lines = []

        for line in lines:
            line = line.strip()
            if line and not line.startswith('#'):
                # This is a segment file - properly resolve and proxy it
                segment_url = resolve_url(variant_url, line)

                # Create proxied URL
                proxied_url = f"/segment?url={requests.utils.quote(segment_url, safe='')}&session_id={session_id}"
                modified_lines.append(proxied_url)
            else:
                modified_lines.append(line)

        modified_playlist = '\n'.join(modified_lines)

        return Response(
            modified_playlist,
            mimetype='application/vnd.apple.mpegurl',
            headers={
                'Access-Control-Allow-Origin': '*',
                'Access-Control-Allow-Methods': 'GET',
                'Cache-Control': 'no-cache, no-store, must-revalidate',
                'Content-Type': 'application/vnd.apple.mpegurl; charset=utf-8'
            }
        )

    except Exception as e:
        print(f"Error serving variant playlist {filename}: {str(e)}")
        return f"Error serving variant playlist: {str(e)}", 500


@app.route("/subtitles.vtt")
def serve_subtitles():
    """Proxy subtitle VTT files with proper CORS headers"""
    session_id = request.args.get('session_id')

    if not session_id or session_id not in sessions:
        return "Invalid session", 400

    session = sessions[session_id]

    if not session.subtitle_url:
        return "No subtitles for this session", 404

    try:
        # Use session headers if available, otherwise use default headers
        headers = session.headers if session.headers else {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36',
            'Accept': '*/*',
            'Referer': extract_base_url(session.m3u8_url)
        }

        resp = requests.get(session.subtitle_url, timeout=10, headers=headers)
        resp.raise_for_status()

        vtt_content = resp.text
        if not vtt_content.startswith('WEBVTT'):
            vtt_content = 'WEBVTT\n\n' + vtt_content

        return Response(
            vtt_content,
            mimetype='text/vtt',
            headers={
                'Access-Control-Allow-Origin': '*',
                'Access-Control-Allow-Methods': 'GET',
                'Cache-Control': 'public, max-age=3600',
                'Content-Type': 'text/vtt; charset=utf-8'
            }
        )

    except Exception as e:
        print(f"Error serving subtitles {session.subtitle_url}: {str(e)}")
        return f"Error serving subtitles: {str(e)}", 500

# Enhanced WebSocket event handlers with better sync handling
@socketio.on('connect')
def handle_connect():
    print(f"Client connected: {request.sid}")


@socketio.on('disconnect')
def handle_disconnect():
    print(f"Client disconnected: {request.sid}")
    session_id = remove_user_from_session(request.sid)
    if session_id:
        socketio.emit('user_left', {
            'user_id': request.sid,
            'username': f'User{request.sid[:4]}'
        }, room=session_id)


@socketio.on('join_session')
def handle_join_session(data):
    session_id = data.get('session_id')
    print(f"User {request.sid} attempting to join session {session_id}")

    if session_id in sessions:
        join_room(session_id)
        add_user_to_session(request.sid, session_id)

        # Set host_id if this is the first user
        session = sessions[session_id]
        if session.host_id is None:
            session.host_id = request.sid
            print(f"User {request.sid} set as host for session {session_id}")

        # Send current session state to the user immediately
        sync_data = session.sync_user(request.sid)
        emit('session_sync', sync_data)

        # Send existing users list to the new user
        existing_users = session_users.get(session_id, set())
        for user_id in existing_users:
            if user_id != request.sid:  # Don't send the new user to themselves
                emit('user_joined', {
                    'user_id': user_id,
                    'username': f'User{user_id[:4]}',
                    'is_existing': True
                })

        # Notify existing users about the new user
        socketio.emit('user_joined', {
            'user_id': request.sid,
            'username': f'User{request.sid[:4]}',
            'is_existing': False
        }, room=session_id, skip_sid=request.sid)

        print(
            f"User {request.sid} successfully joined session {session_id}, sent {len(existing_users) - 1} existing users")
    else:
        print(f"Session {session_id} not found for user {request.sid}")


@socketio.on('playback_update')
def handle_playback_update(data):
    session_id = get_user_session(request.sid)
    if session_id and session_id in sessions:
        session = sessions[session_id]
        print(f"STUPID CURRENT TIME {session.current_time}")
        # Process update immediately without throttling
        updated = session.update_playback_state(
            data.get('is_playing', False),
            data.get('current_time', 0),
            request.sid,
            force_sync=data.get('force_sync', False)
        )

        if updated:
            print(f"Playback state updated immediately for session {session_id}")
        else:
            print(f"No update needed for session {session_id}")
    else:
        print(f"User {request.sid} not found in any session for playback update")


@socketio.on('request_sync')
def handle_request_sync(data):
    session_id = get_user_session(request.sid)
    if session_id and session_id in sessions:
        session = sessions[session_id]
        sync_data = session.sync_user(request.sid)
        emit('session_sync', sync_data)
        print(f"Force sync sent to user {request.sid} in session {session_id}")
    else:
        print(f"User {request.sid} not found for force sync request")


@app.route("/youtube_merged_stream")
def youtube_merged_stream():
    """Provide merged video+audio stream URLs for different qualities"""
    video_url = request.args.get("video_url")
    quality = request.args.get("quality", "720")

    if not video_url:
        return jsonify({"error": "Missing video_url parameter"}), 400

    try:
        quality_int = int(quality)
    except ValueError:
        return jsonify({"error": "Invalid quality parameter"}), 400

    # Define format selectors for different qualities with audio
    format_selectors = {
        1080: "bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]/bestvideo[height<=1080]+bestaudio/best[height<=1080]",
        720: "bestvideo[height<=720][ext=mp4]+bestaudio[ext=m4a]/bestvideo[height<=720]+bestaudio/best[height<=720]",
        480: "bestvideo[height<=480][ext=mp4]+bestaudio[ext=m4a]/bestvideo[height<=480]+bestaudio/best[height<=480]",
        360: "bestvideo[height<=360][ext=mp4]+bestaudio[ext=m4a]/bestvideo[height<=360]+bestaudio/best[height<=360]",
        240: "bestvideo[height<=240][ext=mp4]+bestaudio[ext=m4a]/bestvideo[height<=240]+bestaudio/best[height<=240]",
        144: "bestvideo[height<=144][ext=mp4]+bestaudio[ext=m4a]/bestvideo[height<=144]+bestaudio/best[height<=144]"
    }

    # Get the format selector for requested quality, fallback to 720p
    format_selector = format_selectors.get(quality_int, format_selectors[720])

    ydl_opts = {
        "format": format_selector,
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "extract_flat": False,
    }

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(video_url, download=False)

            if not info.get("url"):
                # Try fallback formats if the preferred format fails
                fallback_selectors = [
                    f"best[height<={quality_int}]",
                    f"bestvideo[height<={quality_int}]+bestaudio",
                    "best"
                ]

                for fallback in fallback_selectors:
                    try:
                        ydl_opts["format"] = fallback
                        with yt_dlp.YoutubeDL(ydl_opts) as fallback_ydl:
                            info = fallback_ydl.extract_info(video_url, download=False)
                            if info.get("url"):
                                break
                    except:
                        continue

                if not info.get("url"):
                    return jsonify({"error": f"No suitable {quality}p format found"}), 404

            return jsonify({
                "url": info["url"],
                "quality": info.get("height", quality_int),
                "format_id": info.get("format_id"),
                "ext": info.get("ext", "mp4"),
                "has_audio": True,  # Merged streams always have audio
                "has_video": True,
                "title": info.get("title"),
                "duration": info.get("duration")
            })

    except Exception as e:
        print(f"Error getting merged stream for quality {quality}p: {e}")
        return jsonify({"error": f"Failed to get {quality}p stream: {str(e)}"}), 500


@app.route("/youtube_adaptive_manifest")
def youtube_adaptive_manifest():
    """Generate an adaptive streaming manifest for YouTube videos"""
    video_url = request.args.get("video_url")
    if not video_url:
        return jsonify({"error": "Missing video_url parameter"}), 400

    try:
        # Extract YouTube info directly instead of making HTTP request
        ydl_opts = {
            "quiet": True,
            "no_warnings": True,
            "skip_download": True,
            "extract_flat": False,
            "no_color": True,
            "no_progress": True,
            "listformats": False,
        }

        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            print(f"Extracting YouTube info for adaptive manifest: {video_url}")
            info = ydl.extract_info(video_url, download=False)

            # Process all available formats
            adaptive_qualities = []
            video_only_formats = []
            audio_only_formats = []

            if "formats" in info and info["formats"]:
                format_groups = {}

                for f in info["formats"]:
                    if not f.get("url"):
                        continue

                    format_info = {
                        "format_id": f.get("format_id"),
                        "url": f["url"],
                        "ext": f.get("ext"),
                        "quality": f.get("height", 0),
                        "width": f.get("width", 0),
                        "height": f.get("height", 0),
                        "fps": f.get("fps", 0),
                        "vcodec": f.get("vcodec"),
                        "acodec": f.get("acodec"),
                        "filesize": f.get("filesize"),
                        "tbr": f.get("tbr", 0),
                        "vbr": f.get("vbr", 0),
                        "abr": f.get("abr", 0),
                        "protocol": f.get("protocol"),
                        "has_video": f.get("vcodec") and f.get("vcodec") != "none",
                        "has_audio": f.get("acodec") and f.get("acodec") != "none"
                    }

                    # Video-only formats for DASH-style streaming
                    if format_info["has_video"] and not format_info["has_audio"]:
                        if format_info["quality"] >= 144:
                            video_only_formats.append(format_info)
                            quality = format_info["quality"]
                            if quality not in format_groups:
                                format_groups[quality] = {}
                            format_groups[quality]["video"] = format_info

                    # Audio-only formats
                    elif format_info["has_audio"] and not format_info["has_video"]:
                        audio_only_formats.append(format_info)

                # Sort formats
                video_only_formats.sort(key=lambda x: x.get("quality", 0), reverse=True)
                audio_only_formats.sort(key=lambda x: x.get("abr", 0), reverse=True)

                # Create adaptive streaming manifests for qualities that can be paired
                best_audio = audio_only_formats[0] if audio_only_formats else None

                if best_audio:
                    for quality, group in format_groups.items():
                        if "video" in group:
                            adaptive_qualities.append({
                                "quality": quality,
                                "video_url": group["video"]["url"],
                                "audio_url": best_audio["url"],
                                "video_format": group["video"],
                                "audio_format": best_audio
                            })

        if not adaptive_qualities:
            return jsonify({"error": "No adaptive streaming qualities available"}), 404

        # Get the base URL for generating absolute URLs
        base_url = request.url_root.rstrip('/')

        # Create HLS-like manifest with multiple quality options
        manifest_lines = ["#EXTM3U", "#EXT-X-VERSION:6"]

        # Add quality variants
        for quality_info in sorted(adaptive_qualities, key=lambda x: x["quality"], reverse=True):
            quality = quality_info["quality"]
            video_format = quality_info["video_format"]
            bandwidth = video_format.get("tbr", 1000) * 1000  # Convert to bits per second

            manifest_lines.append(
                f"#EXT-X-STREAM-INF:BANDWIDTH={bandwidth},RESOLUTION={video_format.get('width', quality*16//9)}x{quality},CODECS=\"{video_format.get('vcodec', 'avc1')},{quality_info['audio_format'].get('acodec', 'mp4a')}\""
            )
            # Use absolute URL instead of relative URL
            manifest_lines.append(f"{base_url}/youtube_quality_stream?video_url={video_url}&quality={quality}")

        manifest_content = "\n".join(manifest_lines)

        return Response(
            manifest_content,
            mimetype='application/vnd.apple.mpegurl',
            headers={
                'Access-Control-Allow-Origin': '*',
                'Access-Control-Allow-Methods': 'GET, OPTIONS',
                'Cache-Control': 'no-cache',
                'Content-Type': 'application/vnd.apple.mpegurl; charset=utf-8'
            }
        )

    except Exception as e:
        print(f"Error generating adaptive manifest: {e}")
        return jsonify({"error": f"Failed to generate manifest: {str(e)}"}), 500


@app.route("/youtube_quality_stream")
def youtube_quality_stream():
    """Serve a specific quality stream with audio merged"""
    video_url = request.args.get("video_url")
    quality = request.args.get("quality")

    if not video_url or not quality:
        return jsonify({"error": "Missing parameters"}), 400

    # Use the merged stream endpoint internally
    return redirect(f"/youtube_merged_stream?video_url={video_url}&quality={quality}")
application = app
if __name__ == "__main__":
    wsgi.server(eventlet.listen(('0.0.0.0', 5000)), app)