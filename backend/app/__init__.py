import os
import logging
import atexit
import threading
import time
from flask import Flask, jsonify, request
from flask_mongoengine import MongoEngine
from flask_cors import CORS
from flask_login import LoginManager, current_user
from flask_bcrypt import Bcrypt
from flask_socketio import SocketIO, emit, join_room, leave_room
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from dotenv import load_dotenv
from bson import ObjectId

# --- Load Environment Variables ---
# Best practice to load this at the very top
load_dotenv()

def _env_flag(name: str, default: bool = False) -> bool:
    """Parse truthy environment flags with sensible defaults."""
    value = os.getenv(name, str(default)).strip().lower()
    return value in {"1", "true", "t", "y", "yes"}


def _env_int(name: str, default: int) -> int:
    value = os.getenv(name)
    if value is None:
        return default
    try:
        return int(value)
    except ValueError:
        logging.getLogger(__name__).warning(
            "Invalid integer for %s=%s. Falling back to %s.",
            name,
            value,
            default,
        )
        return default


def _should_start_background_service(app, service_flag: str, default_enabled: bool = True) -> bool:
    """Gate background services so production can run them on one designated owner process only."""
    service_enabled = _env_flag(service_flag, default=default_enabled)
    if not service_enabled:
        logger.info("%s disabled via %s.", service_flag, service_flag)
        return False

    if app.config.get('DEBUG', False):
        return True

    # In production, require a designated owner process to avoid duplicate workers.
    owner_enabled = _env_flag('BACKGROUND_SERVICE_OWNER', default=False)
    if not owner_enabled:
        logger.info(
            "%s skipped because BACKGROUND_SERVICE_OWNER is not enabled in production.",
            service_flag,
        )
        return False
    return True


# --- Configure Logging ---
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(name)s - %(levelname)s - %(message)s')

SUPPRESS_SOCKET_LOGS = _env_flag('SUPPRESS_SOCKET_LOGS', default=True)

if SUPPRESS_SOCKET_LOGS:
    for logger_name, level in (
        ('app.socket_manager', logging.WARNING),
        ('app.moapi.mo_api', logging.WARNING),
        ('apscheduler', logging.WARNING),
        ('apscheduler.scheduler', logging.WARNING),
        ('websocket', logging.WARNING),
        ('engineio', logging.ERROR),
        ('socketio', logging.ERROR),
        ('werkzeug', logging.CRITICAL),  # Suppress werkzeug WSGI errors (including disconnect race conditions)
    ):
        logging.getLogger(logger_name).setLevel(level)
else:
    logging.getLogger('werkzeug').setLevel(logging.WARNING)  # Quiets the default Flask request logger
logger = logging.getLogger(__name__)

# --- Initialize Flask Extensions ---
# Extensions are instantiated globally and then initialized within the app factory
db = MongoEngine()
login_manager = LoginManager()
bcrypt = Bcrypt()
def _rate_limit_key():
    try:
        if current_user and current_user.is_authenticated:
            return f"user:{current_user.get_id()}"
    except Exception:
        pass
    return get_remote_address()

# Configure rate limiter storage backend from environment.
_rate_limit_storage = os.getenv('RATELIMIT_STORAGE_URI')
if _rate_limit_storage:
    limiter = Limiter(key_func=_rate_limit_key, default_limits=None, storage_uri=_rate_limit_storage)
    logger.info(f"Rate limiter storage configured from environment: {_rate_limit_storage}")
else:
    # Explicitly use memory backend to avoid flask_limiter warning.
    limiter = Limiter(key_func=_rate_limit_key, default_limits=None, storage_uri='memory://')
    logger.debug("RATELIMIT_STORAGE_URI not set; using in-memory rate limit storage.")

SOCKETIO_PING_INTERVAL = _env_int('SOCKETIO_PING_INTERVAL', 25)
SOCKETIO_PING_TIMEOUT = _env_int('SOCKETIO_PING_TIMEOUT', 90)
SOCKETIO_MAX_HTTP_BUFFER = _env_int('SOCKETIO_MAX_HTTP_BUFFER', 2 * 1024 * 1024)
socketio = SocketIO(
    logger=not SUPPRESS_SOCKET_LOGS,
    engineio_logger=not SUPPRESS_SOCKET_LOGS,
    async_mode='threading',
    ping_interval=SOCKETIO_PING_INTERVAL,
    ping_timeout=SOCKETIO_PING_TIMEOUT,
    max_http_buffer_size=SOCKETIO_MAX_HTTP_BUFFER,
    always_connect=True,
    cors_allowed_origins='*',
)

# --- Application Factory ---

def create_app():
    """
    Factory function to create and configure the Flask application.
    This pattern promotes testability and avoids circular imports.
    """
    app = Flask(__name__)

    # --- Load Configuration ---
    from app.config import AppConfig
    app.config.from_object(AppConfig)

    # --- Initialize Extensions with App Context ---
    db.init_app(app)
    login_manager.init_app(app)
    bcrypt.init_app(app)
    # Initialize rate limiter with application so individual routes can use @limiter.limit
    limiter.init_app(app)

    # --- CORS Configuration ---
    # Configure CORS for both standard HTTP requests and WebSocket connections
    frontend_url = os.getenv('FRONTEND_URL', 'http://localhost:5173')
    socketio.init_app(
        app,
        cors_allowed_origins='*',
        ping_interval=SOCKETIO_PING_INTERVAL,
        ping_timeout=SOCKETIO_PING_TIMEOUT,
        max_http_buffer_size=SOCKETIO_MAX_HTTP_BUFFER,
        always_connect=True,
    )
    
    # Allow CORS for API routes - more permissive in development
    if app.config.get('DEBUG', False):
        CORS(app, supports_credentials=True, origins='*')
    else:
        # In production, explicitly allow the Vercel frontend
        allowed_origins = [
            frontend_url,
            "https://tradeeasy-frontend.vercel.app",
            "http://127.0.0.1:5173"
        ]
        CORS(
            app,
            resources={r"/api/*": {"origins": allowed_origins}},
            supports_credentials=True,
            allow_headers=['Content-Type', 'Authorization'],
            expose_headers=['Content-Type'],
        )

    # --- Singleton WebSocket Manager Initialization ---
    with app.app_context():
        from app.socket_manager import MO_WebSocket_Manager

        socket_manager = None
        task_scheduler = None

        # Instantiate/start only on the designated owner process in production.
        if _should_start_background_service(app, 'ENABLE_SOCKET_MANAGER', default_enabled=True):
            # This allows manager background threads to emit data to connected clients.
            # Keep force_connect disabled so off-hours do not continuously reconnect.
            socket_manager = MO_WebSocket_Manager(socketio_server=socketio, force_connect=False)
            socket_manager.start()

        # --- Initialize Task Scheduler for Background Jobs ---
        if _should_start_background_service(app, 'ENABLE_SCHEDULER', default_enabled=True):
            from app.scheduler import init_scheduler
            task_scheduler = init_scheduler(app)

        # --- Graceful Shutdown Hook ---
        # Register the shutdown function to be called when the app exits.
        # This ensures WebSocket connections and scheduled tasks are closed cleanly.
        def cleanup():
            if socket_manager:
                socket_manager.shutdown()
            if task_scheduler:
                task_scheduler.shutdown()
        
        atexit.register(cleanup)

    # --- Register Blueprints for API Routes ---
    # Grouping blueprint imports and registrations for better organization
    from .routes import auth, charts, markets, orders, portfolio, profile, search, stock, trade, watchlist
    from .db_scrips_populate import data_management_bp
    
    app.register_blueprint(auth.auth_bp, url_prefix='/api')
    app.register_blueprint(charts.charts_bp, url_prefix='/api')
    app.register_blueprint(markets.markets_bp, url_prefix='/api')
    app.register_blueprint(orders.orders_bp, url_prefix='/api')
    app.register_blueprint(portfolio.portfolio_bp, url_prefix='/api')
    app.register_blueprint(profile.profile_bp, url_prefix='/api')
    app.register_blueprint(search.search_bp, url_prefix='/api')
    app.register_blueprint(stock.stock_bp, url_prefix='/api')
    app.register_blueprint(trade.trade_bp, url_prefix='/api')
    app.register_blueprint(watchlist.watchlist_bp, url_prefix='/api')
    app.register_blueprint(data_management_bp, url_prefix='/api/data')

    # Ensure important indexes exist for optimized search queries
    try:
        from app.models import AQScrip
        try:
            AQScrip.ensure_indexes()
            logger.info("Ensured AQScrip indexes for optimized search performance.")
        except Exception as e:
            # Handle index options conflicts (e.g., existing text index with different weights)
            msg = str(e)
            conflict_code = getattr(e, 'code', None)
            if 'IndexOptionsConflict' in msg or conflict_code == 85:
                try:
                    coll = AQScrip._get_collection()
                    idx_info = coll.index_information()
                    # Find any text indexes and report their names and weights
                    text_indexes = {}
                    for name, info in idx_info.items():
                        # pymongo stores the index spec in 'key' and 'weights' for text indexes
                        if info.get('weights') or any(k[1] == 'text' for k in info.get('key', [])):
                            text_indexes[name] = info.get('weights') or info
                    if text_indexes:
                        logger.debug(
                            "Found existing text index(es) on AQScrip which differ from desired configuration: %s. "
                            "Skipping creation of conflicting text index. To migrate to the new text index, drop the existing text index(s) and restart the app.",
                            text_indexes
                        )
                    else:
                        logger.warning(f"Failed to ensure AQScrip indexes on startup: {e}")
                except Exception as inner:
                    logger.warning(f"Failed to inspect existing AQScrip indexes after IndexOptionsConflict: {inner}; original error: {e}")
            else:
                logger.warning(f"Failed to ensure AQScrip indexes on startup: {e}")
    except Exception as e:
        logger.warning(f"Failed to load AQScrip model to ensure indexes: {e}")

    # --- Health Check Endpoint ---
    @app.route('/')
    def health_check():
        return jsonify({"status": "healthy", "message": "TradeEasy API is running"}), 200

    # --- Configure Flask-Login Handlers ---
    login_manager.login_view = 'auth.login' # Points to the login function in the auth blueprint

    @login_manager.user_loader
    def load_user(user_id):
        """Loads a user from the database for session management."""
        from .models import User
        try:
            return User.objects(id=ObjectId(user_id)).first()
        except Exception as e:
            logger.error(f"Error loading user {user_id}: {e}")
            return None

    @login_manager.unauthorized_handler
    def unauthorized():
        """Returns a consistent 401 Unauthorized error response."""
        return jsonify({
            "success": False,
            "message": "Authentication required. Please log in."
        }), 401

    # --- Session Idle Timeout Middleware ---
    @app.before_request
    def check_session_timeout():
        """Check if the session has been idle for too long."""
        from flask_login import current_user
        from flask import session
        from datetime import datetime
        from flask_login import logout_user

        allow_graceful_auth_paths = {
            '/api/check-auth',
            '/api/logout',
        }
        
        if current_user.is_authenticated:
            now = datetime.utcnow()
            last_activity = session.get('last_activity')
            
            # Update timestamp at the start to prevent race conditions
            session['last_activity'] = now.isoformat()
            session.modified = True
            
            # Check if previous activity was too long ago
            if last_activity:
                # Handle multiple possible types: isoformat string, datetime object, or float timestamp
                last_activity_dt = None
                
                if isinstance(last_activity, str):
                    try:
                        last_activity_dt = datetime.fromisoformat(last_activity)
                    except (ValueError, TypeError):
                        logger.warning(f"Invalid last_activity string format for user {current_user.client_id}")
                elif isinstance(last_activity, datetime):
                    last_activity_dt = last_activity
                elif isinstance(last_activity, (int, float)):
                    try:
                        last_activity_dt = datetime.utcfromtimestamp(last_activity)
                    except (ValueError, OSError):
                        logger.warning(f"Invalid last_activity timestamp for user {current_user.client_id}")
                
                # Only check timeout if we successfully parsed the timestamp
                if last_activity_dt:
                    idle_duration = now - last_activity_dt
                    if idle_duration > app.config['SESSION_IDLE_TIMEOUT']:
                        logger.info(f"Session expired due to inactivity for user {current_user.client_id} (idle: {idle_duration})")
                        logout_user()
                        session.clear()
                        if request.path in allow_graceful_auth_paths:
                            return None
                        return jsonify({
                            "success": False,
                            "message": "Session expired due to inactivity. Please log in again."
                        }), 401

    # --- Configure SocketIO Event Handlers ---
    @socketio.on('connect')
    def handle_connect():
        """
        Handles new client connections by sending the latest cached data
        to immediately populate their UI and registering their watchlist stocks.
        """
        try:
            from flask_login import current_user
            
            logger.info(f"Client connected: {request.sid}")
            
            # Get the singleton instance of the manager
            manager = MO_WebSocket_Manager()
            
            # If user is authenticated, register their watchlist stocks for real-time updates
            if current_user.is_authenticated:
                try:
                    manager.register_user_watchlist_stocks(current_user.id)
                except Exception as e:
                    logger.error(f"Error registering watchlist stocks for user {current_user.id}: {e}")

                # Also register current portfolio holdings for real-time updates
                try:
                    manager.register_user_portfolio_stocks(current_user.id)
                except Exception as e:
                    logger.error(f"Error registering portfolio stocks for user {current_user.id}: {e}")
            
            # Send the latest cached index data to the newly connected client
            latest_indices = manager.get_latest_indices_data()
            if latest_indices:
                emit('initial_indices', latest_indices, room=request.sid)

            # Scope the stock snapshot to the user's own symbols so the payload
            # does not grow unboundedly as the global cache fills up.
            user_symbols = None
            if current_user.is_authenticated:
                user_id_str = str(current_user.id)
                with manager.subscription_lock:
                    user_scrip_keys = set(manager.user_subscriptions.get(user_id_str, set()))
                sym_set = set()
                for key in user_scrip_keys:
                    parts = key.split(':')  # "EXCHANGE:EXCHANGE_TYPE:SCRIPCODE"
                    if len(parts) == 3:
                        exchange_part, _, scripcode_part = parts
                        map_key = f"{exchange_part}:{scripcode_part}"
                        sym = manager.scrip_to_symbol_map.get(map_key)
                        if sym:
                            sym_set.add(sym)
                if sym_set:
                    user_symbols = list(sym_set)

            sid = request.sid

            latest_stock_prices = manager.get_latest_stock_data(symbols=user_symbols)
            if latest_stock_prices:
                emit('initial_stock_prices', latest_stock_prices, room=sid)

            # Re-emit a short time later in case background warm-up completed after
            # the initial snapshot was sent.
            def _emit_updated_stock_prices():
                time.sleep(0.35)
                latest = manager.get_latest_stock_data(symbols=user_symbols)
                if latest:
                    socketio.emit('initial_stock_prices', latest, room=sid)

            socketio.start_background_task(_emit_updated_stock_prices)

            # Inform client of current market status
            market_open = manager.mo_api.market_hours.is_market_open()
            emit('market_status', {"isOpen": market_open}, room=sid)
        except Exception as e:
            logger.error(f"Error in connect handler: {e}", exc_info=True)

    @socketio.on('disconnect')
    def handle_disconnect():
        """Logs when a client disconnects."""
        try:
            logger.info(f"Client disconnected: {request.sid}")
        except Exception as e:
            logger.error(f"Error in disconnect handler: {e}", exc_info=True)

    # --- Room Isolation Handlers (safe against disconnect race conditions) ---
    @socketio.on('join_room')
    def handle_join_room(data):
        room = (data or {}).get('room')
        if room:
            try:
                join_room(room)
                logger.debug(f"Client {request.sid} joined room: {room}")
            except ValueError:
                logger.debug(f"Skipped join_room({room}): client {request.sid} already disconnected.")

    @socketio.on('leave_room')
    def handle_leave_room(data):
        room = (data or {}).get('room')
        if room:
            try:
                leave_room(room)
                logger.debug(f"Client {request.sid} left room: {room}")
            except ValueError:
                logger.debug(f"Skipped leave_room({room}): client {request.sid} already disconnected.")

    logger.info("Flask application created and configured successfully.")
    return app