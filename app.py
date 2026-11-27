#app.py
from collections import defaultdict
from datetime import datetime, timezone
import logging
import secrets
import sqlite3
import time
from flask import Flask, render_template, jsonify, request, session, g
from dotenv import load_dotenv
import os
import requests
from rag import rag_pipeline
from predefined_metadata import page_metadata

load_dotenv()

app = Flask(__name__)
app.secret_key = os.getenv('SECRET_KEY')
if not app.secret_key:
    raise RuntimeError("SECRET_KEY environment variable must be set")

app.config.update(
    MAX_CONTENT_LENGTH=10 * 1024 * 1024,  # 10 MB max upload
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE='Lax',
    SESSION_COOKIE_SECURE=os.getenv('SESSION_COOKIE_SECURE', 'false').lower() == 'true',
)

groq_api_key = os.getenv("GROQ_API_KEY")
logger = logging.getLogger(__name__)

# Simple in-memory per-IP rate limiter
_rate_limit_store = defaultdict(list)

def is_rate_limited(key, limit=30, window_seconds=60):
    now = time.monotonic()
    timestamps = [t for t in _rate_limit_store[key] if now - t < window_seconds]
    if len(timestamps) >= limit:
        _rate_limit_store[key] = timestamps
        return True
    timestamps.append(now)
    _rate_limit_store[key] = timestamps
    return False

# Predefined page metadata topics
page_metadata = page_metadata


# Initialize SQLite database for tracking
DATABASE = 'trackingdb.db'

def get_db():
    if 'db' not in g:
        g.db = sqlite3.connect(DATABASE)
        g.db.row_factory = sqlite3.Row
    return g.db

@app.teardown_appcontext
def close_db(exception):
    db = g.pop('db', None)
    if db is not None:
        db.close()

# Initialize database schema
def init_db():
    with app.app_context():
        db = get_db()
        db.execute('''
            CREATE TABLE IF NOT EXISTS user_tracking (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                page TEXT NOT NULL,
                topics TEXT,
                time_spent INTEGER DEFAULT 0,
                clicks INTEGER DEFAULT 0,
                timestamp TEXT NOT NULL
            )
        ''')
        db.commit()

# Helper function to get topics for a page
def get_page_topics(page):
    page_data = page_metadata.get(page, {})
    topics = page_data.get('topics', [])
    return ','.join(topics) if topics else ''

# API endpoint to track user interactions
@app.route('/track_interaction', methods=['POST'])
def track_interaction():
    try:
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify({'error': 'Invalid JSON payload'}), 400

        page = data.get('page', '')
        if not isinstance(page, str) or page not in page_metadata:
            return jsonify({'error': 'Invalid page'}), 400

        clicks = data.get('clicks', 0)
        time_spent = data.get('timeSpent', 0)
        if (
            isinstance(clicks, bool) or not isinstance(clicks, int) or clicks < 0 or clicks > 10000
            or isinstance(time_spent, bool) or not isinstance(time_spent, int) or time_spent < 0 or time_spent > 86400
        ):
            return jsonify({'error': 'Invalid interaction metrics'}), 400

        session_id = session.get('session_id')
        if not session_id:
            session_id = f"sess-{secrets.token_urlsafe(32)}"
            session['session_id'] = session_id

        topics = get_page_topics(page)  # Get predefined topics for the page

        db = get_db()
        
        # Update existing record or create new one
        cursor = db.execute('''
            SELECT id, clicks, time_spent 
            FROM user_tracking 
            WHERE session_id = ? AND page = ? 
            ORDER BY timestamp DESC LIMIT 1
        ''', (session_id, page))
        
        existing_record = cursor.fetchone()
        
        if existing_record:
            # Update existing record
            db.execute('''
                UPDATE user_tracking 
                SET clicks = clicks + ?, time_spent = time_spent + ?
                WHERE id = ?
            ''', (clicks, time_spent, existing_record['id']))
        else:
            # Create new record with predefined topics
            db.execute('''
                INSERT INTO user_tracking (session_id, page, topics, clicks, time_spent, timestamp)
                VALUES (?, ?, ?, ?, ?, ?)
            ''', (
                session_id,
                page,
                topics,  # Using predefined topics
                clicks,
                time_spent,
                datetime.now(timezone.utc).isoformat()
            ))
        
        db.commit()
        return jsonify({'status': 'success'})
    except Exception:
        logger.exception("Error in /track_interaction")
        return jsonify({'error': 'Failed to track interaction'}), 500


# Routes for pages
@app.route('/')
def index():
    return render_template('index.html')

@app.route('/blog')
def blog():
    return render_template('blog.html')

@app.route('/courses')
def courses():
    return render_template('courses.html')

@app.route('/dsa-guide')
def dsa_guide():
    return render_template('dsa-guide.html')

@app.route('/fullstack')
def fullstack():
    return render_template('fullstack.html')

@app.route('/java')
def java():
    return render_template('java.html')

@app.route('/soft_test')
def soft_test():
    return render_template('soft_test.html')

@app.route('/login')
def login():
    return render_template('login.html')

@app.route('/questions')
def questions():
    return render_template('questions.html')

# Route to generate session context
def generate_session_context():
    try:
        session_id = session.get('session_id')
        if not session_id:
            return []

        db = get_db()
        cursor = db.execute('''
            SELECT page, topics, 
                COALESCE(time_spent, 0) as time_spent, 
                COALESCE(clicks, 0) as clicks
            FROM user_tracking
            WHERE session_id = ?
            ORDER BY timestamp DESC
        ''', (session_id,))
        
        data = cursor.fetchall()
        if not data:
            return []

        # Build session context using predefined metadata and actual behavior
        context = []
        for row in data:
            if row and row['page']:
                # Get predefined importance
                base_importance = page_metadata.get(row['page'], {}).get('importance', 1)
                # Calculate interaction score (normalized)
                interaction_score = (row['time_spent'] * 0.7 + row['clicks'] * 0.3) / 100
                # Combine predefined importance with actual interaction
                total_importance = base_importance * (1 + interaction_score)
                
                context.append({
                    "page": row['page'],
                    "topics": row['topics'].split(',') if row['topics'] else [],
                    "importance": total_importance
                })
        
        return context
    except Exception as e:
        print(f"Error generating context: {str(e)}")
        return []

# Prepare input text for LLaMA3 model
def prepare_input_for_llama(context):
    if not context:
        return "No user browsing history available. Please generate 5 general queries."

    context_text = "User's browsing session context:\n"
    for page in context:
        page_name = page['page'] if page['page'] in page_metadata else 'unknown'
        context_text += f"Page: {page_name}\n"
        context_text += f"Topics: {', '.join(page['topics'])}\n"
        context_text += f"Importance Score: {page['importance']:.2f}\n\n"
    context_text += (
        """
        Based on this detailed analysis, generate 5 queries that meet these criteria:

        1. Specificity: Be specific and actionable, generate queries user may have time of course purchase.
        2. Learning Path: Support their apparent learning goals based on browsing patterns
        3. Return exactly 5 numbered queries (1-5)
        4. Focus on codebuddy platform content
        5. No explanations or additional commentary
        6. Ensure queries are specific to programming education
        """
    )
    return context_text

# Function to interact with the GROQ API for generating queries
def generate_queries_using_groq(input_text):
    if not groq_api_key:
        return ["Error: GROQ API key not configured."]

    url = "https://api.groq.com/openai/v1/chat/completions"
    headers = {
        "Authorization": f"Bearer {groq_api_key}",
        "Content-Type": "application/json"
    }
    system_prompt = (
        "You are a specialized query generator for the Codebuddy 2.0 learning platform, "
        "focused on programming, software testing, data structures, algorithms, and educational resources."
    )
    payload = {
        "model": "llama3-8b-8192",
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": input_text}
        ],
        "max_tokens": 200,
        "temperature": 0.2,
        "top_p": 0.9,
    }
    
    try:
        response = requests.post(url, headers=headers, json=payload, timeout=10)
        response.raise_for_status()
        result = response.json()
        if "choices" in result and len(result["choices"]) > 0:
            return result["choices"][0]["message"]["content"]
        return ["Error: Invalid API response format"]
    except requests.exceptions.RequestException:
        logger.exception("Groq API request failed")
        return ["Error: Failed to generate queries."]
    except Exception:
        logger.exception("Unexpected error generating queries")
        return ["Error: Something went wrong."]

# Route to generate dynamic queries
@app.route('/generate_queries', methods=['GET'])
def generate_dynamic_queries():
    if is_rate_limited(f"gen:{request.remote_addr}", limit=20, window_seconds=60):
        return jsonify({"error": "Rate limit exceeded"}), 429
    try:
        context = generate_session_context()
        input_text = prepare_input_for_llama(context)
        queries = generate_queries_using_groq(input_text)
        
        if isinstance(queries, str):
            # Split string into list, filter out empty lines
            query_list = [q.strip() for q in queries.split('\n') if q.strip()]
            return jsonify({"queries": query_list})
        return jsonify({"queries": queries})
    except Exception:
        logger.exception("Error in /generate_queries")
        return jsonify({"error": "Failed to generate queries", "queries": ["Error generating queries."]}), 500
    
# Routes for PDF upload and search
@app.route('/upload_pdf', methods=['POST'])
def upload_pdf():
    if is_rate_limited(f"upload:{request.remote_addr}", limit=5, window_seconds=60):
        return jsonify({"error": "Rate limit exceeded"}), 429

    if 'file' not in request.files:
        return jsonify({"error": "No file uploaded"}), 400
    
    file = request.files['file']
    if not file or not file.filename:
        return jsonify({"error": "No selected file"}), 400
    
    if file.filename.lower().endswith('.pdf'):
        header = file.stream.read(5)
        file.stream.seek(0)
        if header != b'%PDF-':
            return jsonify({"error": "Invalid PDF file content."}), 400

        try:
            filename = rag_pipeline.upload_and_process_pdf(file)
            return jsonify({"message": f"PDF {filename} uploaded and processed successfully"})
        except Exception:
            logger.exception("Error in /upload_pdf")
            return jsonify({"error": "Failed to process PDF"}), 500
    
    return jsonify({"error": "Invalid file type. Please upload a PDF."}), 400

@app.route('/search', methods=['POST'])
def search_query():
    if is_rate_limited(f"search:{request.remote_addr}", limit=30, window_seconds=60):
        return jsonify({"error": "Rate limit exceeded"}), 429

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "No data provided"}), 400

    query = data.get('query', '')
    if not isinstance(query, str) or not query.strip():
        return jsonify({"error": "No query provided"}), 400
    if len(query) > 1000:
        return jsonify({"error": "Query too long"}), 400
    
    result = rag_pipeline.search_pdf(query.strip())
    if "error" in result:
        return jsonify({"error": "Search failed"}), 500
    return jsonify(result)


if __name__ == '__main__':
    init_db()
    debug_mode = os.getenv('FLASK_DEBUG', 'false').lower() == 'true'
    app.run(debug=debug_mode)