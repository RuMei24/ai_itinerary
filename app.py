import datetime
from flask import Flask, render_template, redirect, flash, url_for, request
from flask_sqlalchemy import SQLAlchemy
from flask_migrate import Migrate
from flask_login import LoginManager, login_user, logout_user, login_required, current_user, UserMixin
from flask_wtf import FlaskForm, CSRFProtect
from wtforms import StringField, PasswordField, SubmitField, IntegerField, TextAreaField
from wtforms.validators import DataRequired, Email, Length, EqualTo, NumberRange, Optional
from werkzeug.security import generate_password_hash, check_password_hash
import secrets
from sqlalchemy import and_, func
from urllib.parse import urlparse, urljoin
import re
from markupsafe import Markup
from dotenv import load_dotenv
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from flask import jsonify, make_response
import os
from openai import OpenAI
client = OpenAI()

load_dotenv()

uri = os.getenv("DATABASE_URL")
if os.getenv("RENDER"):               
    if not uri:
        raise RuntimeError("DATABASE_URL must be set on Render")
else:
    uri = uri or "sqlite:///ai_itinerary.db"

if uri.startswith("postgres://"):
    uri = uri.replace("postgres://", "postgresql+psycopg2://", 1)

executor = ThreadPoolExecutor(max_workers=2)
_pending_jobs = set() 

app = Flask(__name__)
app.config["SECRET_KEY"] = os.getenv("SECRET_KEY", "dev-secret")
app.config["SQLALCHEMY_DATABASE_URI"] = uri
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False

csrf = CSRFProtect(app)
db = SQLAlchemy(app)
migrate = Migrate(app, db)

login_manager = LoginManager(app)
login_manager.login_view = "login"

def _start_generation_async(trip_id: int):
    if trip_id in _pending_jobs:
        return
    _pending_jobs.add(trip_id)

    def _run():
        with app.app_context():
            trip = db.session.get(Trip, trip_id)
            _generate_and_save_itinerary(trip)  
        _pending_jobs.discard(trip_id)

    executor.submit(_run)


def build_itinerary_html(trip, members_with_prefs, trip_pref):
    def split_list(text):
        if not text:
            return []
        parts = re.split(r'[\n,;]+', text)
        return [p.strip(" -•\t\r") for p in parts if p and p.strip(" -•\t\r")]

    members_summary = []
    for tm, user, mp in members_with_prefs:
        members_summary.append({
            "name": getattr(user, "display_name", None) or user.email,
            "budget": mp.budget,
            "attractions": split_list(mp.attractions),
            "shops": split_list(mp.shops),
            "beauty": split_list(mp.beauty),
            "food": split_list(mp.food),                    
            "notes": (mp.additional_notes or "").strip(),
        })

    owner_summary = {
        "budget": getattr(trip_pref, "budget", None) if trip_pref else None,
        "attractions": split_list(getattr(trip_pref, "attractions", None) if trip_pref else None),
        "shops": split_list(getattr(trip_pref, "shops", None) if trip_pref else None),
        "beauty": split_list(getattr(trip_pref, "beauty", None) if trip_pref else None),
        "food": split_list(getattr(trip_pref, "food", None) if trip_pref else None),   
        "notes": (getattr(trip_pref, "additional_notes", "") or "").strip() if trip_pref else "",
    }

    prompt_lines = [
        f"You are an expert travel planner. Create a practical {trip.num_days}-day itinerary for {trip.destination}.",
        "Respect budgets and interests. Use real restaurant/cafe/salon names when possible.",
        "",
        "CRITICAL RULES:",
        "- Do NOT include specific times or time ranges.",
        "- Do NOT use 'morning/afternoon/evening'.",
        "- Provide an ordered flow per day with brief logistics (e.g., subway line, short walk), but no durations.",
        "",
        'HTML ONLY (no markdown):',
        '- Each day: <section class="day"><h3>Day X: [Theme]</h3><ul>...</ul></section>',
        '- Each item: <li><strong>Place</strong> – short description; optional logistics.</li>',
        '- Include at least one breakfast, one lunch, and one dinner per day.',
        '- Finish with <section class="tips"><h3>Tips</h3><ul>...</ul></section>.',
        "",
        "Trip summary:",
        f"- Title: {trip.title}",
        f"- Destination: {trip.destination}",
        f"- Days: {trip.num_days}",
        f"- People: {trip.num_people}",
        "",
        "Owner preferences:",
        f"- Budget: {owner_summary['budget']}",
        f"- Attractions: {', '.join(owner_summary['attractions'])}",
        f"- Shops: {', '.join(owner_summary['shops'])}",
        f"- Beauty: {', '.join(owner_summary['beauty'])}",
        f"- Food: {', '.join(owner_summary['food'])}",        
        f"- Notes: {owner_summary['notes']}",
        "",
        "Member preferences:",
    ]
    for p in members_summary:
        prompt_lines += [
            f"- {p['name']}:",
            f"  Budget: {p['budget']}",
            f"  Attractions: {', '.join(p['attractions'])}",
            f"  Shops: {', '.join(p['shops'])}",
            f"  Beauty: {', '.join(p['beauty'])}",
            f"  Food: {', '.join(p['food'])}",                
            f"  Notes: {p['notes']}",
        ]
    prompt = "\n".join(prompt_lines)

    used_ai, ai_error, html_itinerary = False, None, None
    try:
        from openai import OpenAI  
        client = OpenAI()
        model = os.getenv("OPENAI_MODEL", "gpt-4o-mini")
        resp = client.chat.completions.create(
            model=model,
            temperature=0.7,
            messages=[
                {"role": "system", "content": "You generate clean, valid HTML only."},
                {"role": "user", "content": prompt},
            ],
        )
        html_itinerary = (resp.choices[0].message.content or "").strip()
        if html_itinerary.startswith("```"):
            html_itinerary = re.sub(r"^```(?:html)?\s*|\s*```$", "", html_itinerary, flags=re.S)
        used_ai = True
    except Exception as e:
        ai_error = str(e)
        days = trip.num_days or 1
        dest = trip.destination or "the city"
        all_attractions = [a for m in members_summary for a in m["attractions"]] or [f"Iconic spot in {dest}"]
        all_shops       = [s for m in members_summary for s in m["shops"]]       or ["Popular shopping street"]
        all_beauty      = [b for m in members_summary for b in m["beauty"]]      or ["Highly rated salon/spa"]
        all_food        = [f for m in members_summary for f in m["food"]]      or ["Highly rated salon/spa"]


        sections = []
        for d in range(1, days + 1):
            anchor = all_attractions[(d - 1) % len(all_attractions)]
            shop   = all_shops[(d - 1) % len(all_shops)]
            beauty = all_beauty[(d - 1) % len(all_beauty)]
            food_pick = (all_food[(d - 1) % len(all_food)] if all_food else None)
            sections.append(f"""
        <section class="day">
        <h3>Day {d}: Around {anchor}</h3>
        <ul>
            <li><strong>Breakfast – Local cafe</strong> – Easy start near your stay.</li>
            <li><strong>{anchor}</strong> – Main attraction; consider booking tickets if needed.</li>
            <li><strong>Lunch – Casual eatery</strong> – Nearby spot with good reviews.</li>
            <li><strong>{shop}</strong> – Browse and pick up souvenirs.</li>
            <li><strong>{beauty}</strong> – Pamper/wellness stop (book ahead).</li>
            <li><strong>Dinner – {('Recommended '+food_pick) if food_pick else 'Recommended restaurant'}</strong> – Reserve if possible.</li>
            <li><strong>Dinner – Recommended restaurant</strong> – Comfortable, mid-budget option.</li>
        </ul>
        </section>
        """)
            tips = """
        <section class="tips">
        <h3>Tips</h3>
        <ul>
            <li>Cluster places by neighborhood to minimize travel.</li>
            <li>Save locations in offline maps.</li>
            <li>Pre-book popular restaurants and salons when possible.</li>
            <li>Check weekly closing days for museums, shops, and salons.</li>
        </ul>
        </section>
        """
        html_itinerary = "\n".join(sections) + tips

    return html_itinerary, used_ai, ai_error


# MODELS------------------------------------------------
class User(db.Model, UserMixin):
    id = db.Column(db.Integer, primary_key=True)
    email = db.Column(db.String(255), unique=True, nullable=False)
    password_hash = db.Column(db.String(255), nullable=False)

    def set_password(self, pw): self.password_hash = generate_password_hash(pw)
    def check_password(self, pw): return check_password_hash(self.password_hash, pw)

@login_manager.user_loader
def load_user(user_id):
    return db.session.get(User, int(user_id))

class Trip(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    title = db.Column(db.String(120), nullable=False)
    destination = db.Column(db.String(120), nullable=True) 
    num_days = db.Column(db.Integer, nullable=False)
    num_people = db.Column(db.Integer, nullable=False)
    trip_code = db.Column(db.String(20), unique=True, index=True,
                          default=lambda: secrets.token_urlsafe(6)[:8].lower())
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    preferences = db.relationship(
    "TripPreference",
    uselist=False,
    backref="trip",
    cascade="all, delete-orphan"
    )


class TripPreference(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    trip_id = db.Column(db.Integer, db.ForeignKey("trip.id"), unique=True, nullable=False)

    budget = db.Column(db.Integer, nullable=True)
    attractions = db.Column(db.Text, nullable=True)  
    shops = db.Column(db.Text, nullable=True)
    beauty = db.Column(db.Text, nullable=True)
    food = db.Column(db.Text, nullable=True)     
    additional_notes = db.Column(db.Text, nullable=True)

class TripMember(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    trip_id = db.Column(db.Integer, db.ForeignKey("trip.id"), nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    role = db.Column(db.String(20), nullable=False, default="member")  
    joined_at = db.Column(db.DateTime, server_default=db.func.now())

    __table_args__ = (db.UniqueConstraint("trip_id", "user_id", name="uq_trip_member"),)

class MemberPreference(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    trip_id = db.Column(db.Integer, db.ForeignKey("trip.id"), nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)

    budget = db.Column(db.Integer, nullable=True)
    attractions = db.Column(db.Text, nullable=True)
    shops = db.Column(db.Text, nullable=True)
    beauty = db.Column(db.Text, nullable=True)
    food = db.Column(db.Text, nullable=True)     
    additional_notes = db.Column(db.Text, nullable=True)
    __table_args__ = (db.UniqueConstraint("trip_id", "user_id", name="uq_member_pref"),)

class TripItinerary(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    trip_id = db.Column(db.Integer, db.ForeignKey("trip.id"), unique=True, nullable=False)
    html = db.Column(db.Text, nullable=True)          
    used_ai = db.Column(db.Boolean, default=False)   
    ai_error = db.Column(db.Text, nullable=True)     
    model = db.Column(db.String(64), nullable=True)   
    generated_at = db.Column(db.DateTime, server_default=db.func.now(), onupdate=db.func.now())

#FORMS-------------------------------------------------
class SignupForm(FlaskForm):
    email = StringField("Email", validators=[DataRequired(), Email()])
    password = PasswordField("Password", validators=[DataRequired(), Length(min=6)])
    confirm_password = PasswordField("Confirm Password", validators=[
        DataRequired(),
        EqualTo("password", message="Passwords must match")
    ])
    submit = SubmitField("Create account")

class LoginForm(FlaskForm):
    email = StringField("Email", validators=[DataRequired(), Email()])
    password = PasswordField("Password", validators=[DataRequired()])
    submit = SubmitField("Log in")

class TripForm(FlaskForm):
    title = StringField("Title", validators=[DataRequired(), Length(max=120)])
    destination = StringField("Destination", validators=[DataRequired(), Length(max=120)])
    num_days = IntegerField("Days", validators=[DataRequired(), NumberRange(min=1, max=60)])
    num_people = IntegerField("People", validators=[DataRequired(), NumberRange(min=1, max=20)])
    submit = SubmitField("Create Trip")

class PrefForm(FlaskForm):
    budget = IntegerField("Budget (number)", validators=[Optional(), NumberRange(min=0)])
    attractions = TextAreaField("Attractions (write your list)", validators=[Optional()])
    shops = TextAreaField("Shops (write your list)", validators=[Optional()])
    beauty = TextAreaField("Beauty (write your list)", validators=[Optional()])
    food = TextAreaField("Food (cuisines/dishes you like)", validators=[Optional()])  
    additional_notes = TextAreaField("Additional notes", validators=[Optional()])
    submit = SubmitField("Save Preferences")

class MemberPrefForm(FlaskForm):
    budget = IntegerField("Budget (number)", validators=[Optional(), NumberRange(min=0)])
    attractions = TextAreaField("Attractions", validators=[Optional()])
    shops = TextAreaField("Shops", validators=[Optional()])
    beauty = TextAreaField("Beauty", validators=[Optional()])
    food = TextAreaField("Food (cuisines/dishes you like)", validators=[Optional()]) 
    additional_notes = TextAreaField("Additional notes", validators=[Optional()])
    submit = SubmitField("Save Preferences")

#ROUTES------------------------------------------------
@app.route("/")
def home():
    return render_template("home.html")

def is_safe_url(target):
    ref_url = urlparse(request.host_url)
    test_url = urlparse(urljoin(request.host_url, target or ""))
    return (test_url.scheme in ("http", "https")) and (ref_url.netloc == test_url.netloc)

@app.route("/signup", methods=["GET", "POST"])
def signup():
    form = SignupForm()
    if form.validate_on_submit():
        email = form.email.data.lower().strip()
        if User.query.filter_by(email=email).first():
            flash("That email is already registered.", "warning")
        else:
            u = User(email=email)
            u.set_password(form.password.data)
            db.session.add(u)
            db.session.commit()
            login_user(u)
            flash("Welcome! Account created.", "success")
            return redirect(url_for("dashboard"))
    return render_template("signup.html", form=form)

@app.route("/login", methods=["GET", "POST"])
def login():
    form = LoginForm()
    if form.validate_on_submit():
        email = form.email.data.lower().strip()
        u = User.query.filter_by(email=email).first()
        if not u or not u.check_password(form.password.data):
            flash("Invalid email or password.", "danger")
        else:
            login_user(u)
            flash("Logged in!", "success")  
            next_url = request.form.get("next") or request.args.get("next")
            if next_url and is_safe_url(next_url):
                return redirect(next_url)
            return redirect(url_for("dashboard"))
    return render_template("login.html", form=form)

@app.route("/logout", methods=["POST"])
@login_required
def logout():
    logout_user()
    flash("Logged out.", "info")
    return redirect(url_for("home"))

@app.route("/dashboard")
@login_required
def dashboard():
    owned_trips = (Trip.query
                   .filter_by(user_id=current_user.id)
                   .order_by(Trip.id.desc())
                   .all())

    invited_trips = (Trip.query
                     .join(TripMember, TripMember.trip_id == Trip.id)
                     .filter(TripMember.user_id == current_user.id)
                     .filter(Trip.user_id != current_user.id)   
                     .distinct()
                     .order_by(Trip.id.desc())
                     .all())

    return render_template("dashboard.html",
                           trips=owned_trips,
                           invited_trips=invited_trips)

@app.route("/trips/create", methods=["GET", "POST"])
@login_required
def trip_create():
    form = TripForm()
    if form.validate_on_submit():
        t = Trip(
            title=form.title.data.strip(),
            destination=form.destination.data.strip(),
            num_days=form.num_days.data,
            num_people=form.num_people.data,
            user_id=current_user.id,
        )
        db.session.add(t)
        db.session.commit()

        owner_link = TripMember(trip_id=t.id, user_id=current_user.id, role="owner")
        db.session.add(owner_link)
        db.session.commit()

        flash("Trip created!", "success")
        return redirect(url_for("trip_detail", code=t.trip_code))
    return render_template("trip_create.html", form=form)

@app.route("/trips/<code>")
@login_required
def trip_detail(code):
    trip = Trip.query.filter_by(trip_code=code).first_or_404()

    is_member = TripMember.query.filter_by(trip_id=trip.id, user_id=current_user.id).first() is not None
    if not is_member:
        flash("Join the trip to view it.", "warning")
        return redirect(url_for('trip_join', code=code))

    received = MemberPreference.query.filter_by(trip_id=trip.id).count()

    has_prefs = bool(trip.preferences)

    submissions = (
        db.session.query(TripMember, MemberPreference)
        .outerjoin(
            MemberPreference,
            and_(
                MemberPreference.trip_id == TripMember.trip_id,
                MemberPreference.user_id == TripMember.user_id,
            )
        )
        .filter(TripMember.trip_id == trip.id)
        .all()
    )

    my_pref_submitted = (
    (db.session.query(func.count(MemberPreference.id))
        .filter(
            MemberPreference.trip_id == trip.id,
            MemberPreference.user_id == current_user.id
        )
        .scalar() or 0) > 0
    )
    received = db.session.query(func.count(MemberPreference.id))\
           .filter(MemberPreference.trip_id == trip.id).scalar() or 0
    itinerary_exists = TripItinerary.query.filter_by(trip_id=trip.id).first() is not None


    return render_template(
        "trip_detail.html",
        trip=trip,
        received=received,
        has_prefs=has_prefs,
        submissions=submissions, 
        my_pref_submitted=my_pref_submitted,
        itinerary_exists=itinerary_exists
    )

@app.route("/trips/<code>/preferences", methods=["GET","POST"])
@login_required
def trip_preferences(code):
    trip = Trip.query.filter_by(trip_code=code).first_or_404()

    if not TripMember.query.filter_by(trip_id=trip.id, user_id=current_user.id).first():
        flash("Join the trip first.", "warning")
        return redirect(url_for("trip_join", code=code))

    prefs = MemberPreference.query.filter_by(trip_id=trip.id, user_id=current_user.id).first()
    form = MemberPrefForm(obj=prefs)  

    if form.validate_on_submit():
        if prefs is None:
            prefs = MemberPreference(trip_id=trip.id, user_id=current_user.id)
            db.session.add(prefs)

        prefs.budget = form.budget.data
        prefs.attractions = (form.attractions.data or "").strip() or None
        prefs.shops = (form.shops.data or "").strip() or None
        prefs.beauty = (form.beauty.data or "").strip() or None
        prefs.food = (form.food.data or "").strip() or None                
        prefs.additional_notes = (form.additional_notes.data or "").strip() or None

        db.session.commit()
        flash("Your preferences were saved.", "success")
        return redirect(url_for("trip_detail", code=trip.trip_code))

    return render_template("trip_preferences.html", trip=trip, form=form)

@app.route("/trips/<code>/generate", methods=["GET", "POST"])
@login_required
def generate_itinerary(code):
    if request.method == "GET":
        return redirect(url_for("view_itinerary", code=code))

    trip = Trip.query.filter_by(trip_code=code).first_or_404()

    is_owner  = (trip.user_id == current_user.id)
    is_member = TripMember.query.filter_by(trip_id=trip.id, user_id=current_user.id).first()
    if not (is_owner or is_member):
        flash("Join the trip to generate it.", "warning")
        return redirect(url_for("trip_join", code=code, next=url_for("view_itinerary", code=code)))

    wants_regen = (request.form.get("regenerate") == "1")
    iti = TripItinerary.query.filter_by(trip_id=trip.id).first()

    if iti and iti.html and not wants_regen:
        return redirect(url_for("view_itinerary", code=trip.trip_code))

    if trip.id in _pending_jobs:
        flash("Already generating…", "info")
        return redirect(url_for("view_itinerary", code=trip.trip_code, pending=1), code=303)

    _start_generation_async(trip.id)
    flash("Generating itinerary…", "info")
    return redirect(url_for("view_itinerary", code=trip.trip_code, pending=1), code=303)
    

@app.route("/trips/<code>/itinerary", methods=["GET"])
@login_required
def view_itinerary(code):
    trip = Trip.query.filter_by(trip_code=code).first_or_404()

    is_owner  = (trip.user_id == current_user.id)
    is_member = TripMember.query.filter_by(trip_id=trip.id, user_id=current_user.id).first()
    if not (is_owner or is_member):
        flash("Join the trip to view it.", "warning")
        return redirect(url_for("trip_join", code=code, next=url_for("view_itinerary", code=code)))

    iti = (db.session.query(TripItinerary)
           .filter(TripItinerary.trip_id == trip.id)
           .first())
    html = Markup(iti.html) if iti and iti.html else None
    version = iti.generated_at.isoformat() if iti and iti.generated_at else ""


    return render_template(
        "generate.html",
        trip=trip,
        itinerary=html,
        used_ai=bool(iti and iti.used_ai),
        ai_error=(iti.ai_error if iti and iti.ai_error else None),
        message=None,
        version=version
    )
def _generate_and_save_itinerary(trip):
    received = (db.session.query(func.count(MemberPreference.id))
                .filter(MemberPreference.trip_id == trip.id)
                .scalar() or 0)
    if received < (trip.num_people or 0):
        return (False, False, f"Waiting for more preferences ({received}/{trip.num_people}).")

    members_with_prefs = (
        db.session.query(TripMember, User, MemberPreference)
        .join(User, User.id == TripMember.user_id)
        .join(MemberPreference,
              (MemberPreference.trip_id == TripMember.trip_id) &
              (MemberPreference.user_id == TripMember.user_id))
        .filter(TripMember.trip_id == trip.id)
        .all()
    )
    trip_pref = getattr(trip, "preferences", None)

    html, used_ai, ai_error = build_itinerary_html(trip, members_with_prefs, trip_pref)

    iti = (db.session.query(TripItinerary)
           .filter(TripItinerary.trip_id == trip.id)
           .first())
    if not iti:
        iti = TripItinerary(trip_id=trip.id)
        db.session.add(iti)

    iti.html = html
    iti.used_ai = used_ai
    iti.ai_error = ai_error
    iti.model = os.getenv("OPENAI_MODEL", "gpt-4o-mini")
    db.session.commit()

    return (True, used_ai, None)

@app.route("/trips/<code>/join", methods=["GET", "POST"])
@login_required
def trip_join(code):
    trip = Trip.query.filter_by(trip_code=code).first_or_404()

    exists = TripMember.query.filter_by(trip_id=trip.id, user_id=current_user.id).first()
    if not exists:
        db.session.add(TripMember(trip_id=trip.id, user_id=current_user.id, role="member"))
        db.session.commit()
        flash("You've joined this trip!", "success")
    else:
        flash("You're already a member of this trip.", "info")

    next_url = request.args.get("next")
    if next_url and is_safe_url(next_url):
        return redirect(next_url)

    return redirect(url_for("trip_detail", code=trip.trip_code))

@app.route("/trips/<code>/delete", methods=["POST"])
@login_required
def trip_delete(code):
    trip = Trip.query.filter_by(trip_code=code).first_or_404()

    if trip.user_id != current_user.id:
        flash("Only the trip owner can delete this trip.", "warning")
        return redirect(url_for("trip_detail", code=trip.trip_code))

    MemberPreference.query.filter_by(trip_id=trip.id).delete(synchronize_session=False)
    TripMember.query.filter_by(trip_id=trip.id).delete(synchronize_session=False)
    TripItinerary.query.filter_by(trip_id=trip.id).delete(synchronize_session=False)
    TripPreference.query.filter_by(trip_id=trip.id).delete(synchronize_session=False)

    db.session.delete(trip)
    db.session.commit()
    flash("Trip deleted.", "success")
    return redirect(url_for("dashboard"))


def _no_cache(resp):
    resp.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
    resp.headers['Pragma'] = 'no-cache'
    resp.headers['Expires'] = '0'
    return resp

@app.route("/trips/<code>/itinerary/status")
@login_required
def itinerary_status(code):
    trip = Trip.query.filter_by(trip_code=code).first_or_404()

    is_owner  = (trip.user_id == current_user.id)
    is_member = TripMember.query.filter_by(trip_id=trip.id, user_id=current_user.id).first()
    if not (is_owner or is_member):
        return _no_cache(make_response(jsonify({"status":"forbidden"}), 403))

    since_raw = request.args.get("since")  
    since = None
    if since_raw:
        try:
            since = datetime.fromisoformat(since_raw.replace("Z","+00:00"))
        except Exception:
            since = None

    iti = TripItinerary.query.filter_by(trip_id=trip.id).first()

    if trip.id in _pending_jobs:
        return _no_cache(make_response(jsonify({"status":"pending"}), 200))

    if iti and iti.html:
      if since and iti.generated_at:
          if iti.generated_at <= since:
              return _no_cache(make_response(jsonify({"status":"pending"}), 200))
      return _no_cache(make_response(jsonify({"status":"ready"}), 200))

    return _no_cache(make_response(jsonify({"status":"empty"}), 200))

if __name__ == "__main__":
    app.run(debug=True)