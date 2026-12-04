# accounts/views.py
import os
import re
import logging
import json
from datetime import datetime, timezone as datetime_timezone
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.shortcuts import render, redirect
from django.http import JsonResponse
from django.contrib import messages
from django.conf import settings
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.views.decorators.http import require_http_methods
from pymongo.errors import PyMongoError
from crisis.services import crisis_stats
from .mongo_auth import (
    create_student, create_staff, authenticate_user,
    create_admin_account, list_admins, list_staff, list_students,
    list_pending_students, get_student_profile,
    find_user_by_identifier,
    get_user_by_id, set_user_password, verify_recovery_answer,
    verify_current_password, update_account_details, update_profile_image,
    delete_account, approve_student_verification,
)
from .id_card_verification import (
    IdCardReadError, OcrUnavailableError, verify_student_id_card,
)
from .session import (
    login_session, logout_session, get_current_user,
    login_required_mongo, role_required,
)
from .student_calculators import CalculatorInputError, calculate_attendance, calculate_gpa
from core.mongo import dashboard_slides, users
from core.storage import (
    IdentityCardStorageError,
    ProfileImageUploadError,
    delete_identity_card,
    delete_profile_image,
    identity_card_download_url,
    save_identity_card,
    save_profile_image,
    save_dashboard_slide,
    delete_dashboard_slide,
    DashboardSlideError,
)

logger = logging.getLogger(__name__)
STATIC_DASHBOARD_SLIDES = [
    'images/img1.jpeg', 'images/img2.jpeg',
    'images/img3.jpeg', 'images/img4.jpeg',
]

ALLOWED_ID_EXT = {'.jpg', '.jpeg', '.png', '.webp', '.pdf'}
MAX_ID_SIZE = 5 * 1024 * 1024   # 5 MB
RECOVERY_QUESTIONS = {
    'pet': "What is your pet's name?",
    'movie': 'What is your favorite movie?',
    'inspiration': 'Who is your inspiration?',
}


def verify_google_recaptcha(token):
    secret_key = settings.RECAPTCHA_SECRET_KEY
    if not token or not secret_key:
        return False

    payload = urlencode({
        'secret': secret_key,
        'response': token,
    }).encode()
    verification_request = Request(
        'https://www.google.com/recaptcha/api/siteverify',
        data=payload,
        headers={'Content-Type': 'application/x-www-form-urlencoded'},
    )
    try:
        with urlopen(verification_request, timeout=3) as response:
            result = json.loads(response.read().decode('utf-8'))
    except (OSError, ValueError, TimeoutError):
        logger.warning('Google reCAPTCHA verification request failed.')
        return False
    return result.get('success') is True


def home_view(request):
    return render(request, 'home.html')


# ============================================================
#  STUDENT SELF-REGISTRATION
# ============================================================
@require_http_methods(["GET", "POST"])
def register_view(request):
    if request.session.get('lpu_user_id'):
        return redirect('accounts:dashboard')

    if request.method == 'POST':
        email = request.POST.get('email', '').strip()
        password = request.POST.get('password', '')
        confirm = request.POST.get('confirm_password', '')
        full_name = request.POST.get('full_name', '').strip()
        reg_no = request.POST.get('registration_number', '').strip()
        department = request.POST.get('department', '').strip()
        year = request.POST.get('year', '').strip()
        recovery_question = request.POST.get('recovery_question', '').strip()
        recovery_answer = request.POST.get('recovery_answer', '')
        id_card = request.FILES.get('id_card')

        errors = []
        if not all([email, password, full_name, reg_no]):
            errors.append("Please fill all required fields.")
        if password != confirm:
            errors.append("Passwords do not match.")
        if len(password) < 6:
            errors.append("Password must be at least 6 characters.")
        if recovery_question not in RECOVERY_QUESTIONS:
            errors.append("Please choose a password recovery question.")
        if not id_card:
            errors.append("LPU ID card image is required.")

        if id_card:
            ext = os.path.splitext(id_card.name)[1].lower()
            if ext not in ALLOWED_ID_EXT:
                errors.append("ID card must be JPG, PNG, WEBP, or PDF.")
            elif id_card.size > MAX_ID_SIZE:
                errors.append("ID card must be under 5 MB.")

        verification_status = 'verified'
        if not errors:
            try:
                matches = verify_student_id_card(id_card, full_name, reg_no)
                if not (
                    matches['name_matches']
                    and matches['registration_number_matches']
                ):
                    verification_status = 'pending'
            except OcrUnavailableError:
                verification_status = 'pending'
            except IdCardReadError:
                logger.exception('Could not read uploaded student ID card')
                verification_status = 'pending'

        if errors:
            for e in errors:
                messages.error(request, e)
            return render(request, 'accounts/register.html', {
                'form_data': request.POST,
            })

        card = None
        try:
            card = save_identity_card(id_card, full_name, reg_no)
            user, err = create_student(
                email=email, password=password, full_name=full_name,
                registration_number=reg_no, department=department,
                year=year,
                recovery_question=RECOVERY_QUESTIONS[recovery_question],
                recovery_answer=recovery_answer,
                id_card=card,
                id_verification_status=verification_status,
            )
        except IdentityCardStorageError as error:
            logger.exception('Could not store uploaded student ID card')
            messages.error(request, str(error))
            return render(request, 'accounts/register.html', {
                'form_data': request.POST,
            })
        except PyMongoError:
            if card:
                try:
                    delete_identity_card(card)
                except IdentityCardStorageError:
                    logger.exception('Could not clean up ID card after account creation failed')
            logger.exception('Could not create student account after ID-card upload')
            messages.error(request, "Your account could not be created. Please try again.")
            return render(request, 'accounts/register.html', {
                'form_data': request.POST,
            })
        if err:
            if card:
                try:
                    delete_identity_card(card)
                except IdentityCardStorageError:
                    logger.exception('Could not clean up ID card after account creation failed')
            messages.error(request, err)
            return render(request, 'accounts/register.html', {
                'form_data': request.POST,
            })

        login_session(request, user)
        if verification_status == 'pending':
            messages.info(
                request,
                "Your account was created and is awaiting staff verification of your ID card.",
            )
            return redirect('accounts:verification_pending')
        messages.success(request, f"Welcome, {full_name}!")
        return redirect('accounts:dashboard')

    return render(request, 'accounts/register.html')


# ============================================================
#  LOGIN / LOGOUT
# ============================================================
@require_http_methods(["GET", "POST"])
def login_view(request):
    if request.session.get('lpu_user_id'):
        return redirect('accounts:dashboard')

    recaptcha_site_key = settings.RECAPTCHA_SITE_KEY
    recaptcha_configured = bool(
        recaptcha_site_key and settings.RECAPTCHA_SECRET_KEY
    )
    recaptcha_context = {
        'recaptcha_site_key': recaptcha_site_key if recaptcha_configured else '',
        'recaptcha_setup_error': not recaptcha_configured and not settings.DEBUG,
        'recaptcha_development_notice': not recaptcha_configured and settings.DEBUG,
    }

    if request.method == 'POST':
        if not recaptcha_configured and not settings.DEBUG:
            messages.error(request, "Login is unavailable until Google reCAPTCHA is configured.")
            return render(request, 'accounts/login.html', recaptcha_context)
        if recaptcha_configured and not verify_google_recaptcha(
            request.POST.get('g-recaptcha-response', ''),
        ):
            messages.error(request, "Please complete the Google reCAPTCHA check.")
            return render(request, 'accounts/login.html', recaptcha_context)

        identifier = request.POST.get('identifier', '').strip()
        password = request.POST.get('password', '')
        user = authenticate_user(identifier, password)
        if user:
            login_session(request, user)
            if user.get('id_verification_status') == 'pending':
                messages.info(
                    request,
                    "Your account is awaiting staff verification of your ID card.",
                )
                return redirect('accounts:verification_pending')
            messages.success(request, f"Welcome back, {user.get('full_name')}!")
            return redirect('accounts:dashboard')
        messages.error(request, "Invalid UID, email, or password.")

    return render(request, 'accounts/login.html', recaptcha_context)


@require_http_methods(["GET", "POST"])
def role_login_view(request, role):
    """Authenticate staff and admins through their dedicated sign-in pages."""
    if role not in ('staff', 'admin'):
        return redirect('accounts:login')
    if request.session.get('lpu_user_id'):
        if request.session.get('lpu_user_role') == role:
            return redirect('accounts:dashboard')
        logout_session(request)

    recaptcha_site_key = settings.RECAPTCHA_SITE_KEY
    recaptcha_configured = bool(recaptcha_site_key and settings.RECAPTCHA_SECRET_KEY)
    recaptcha_context = {
        'recaptcha_site_key': recaptcha_site_key if recaptcha_configured else '',
        'recaptcha_setup_error': not recaptcha_configured and not settings.DEBUG,
        'recaptcha_development_notice': not recaptcha_configured and settings.DEBUG,
        'login_role': role,
    }
    if request.method == 'POST':
        if not recaptcha_configured and not settings.DEBUG:
            messages.error(request, "Login is unavailable until Google reCAPTCHA is configured.")
            return render(request, f'accounts/login_{role}.html', recaptcha_context)
        if recaptcha_configured and not verify_google_recaptcha(request.POST.get('g-recaptcha-response', '')):
            messages.error(request, "Please complete the Google reCAPTCHA check.")
            return render(request, f'accounts/login_{role}.html', recaptcha_context)

        user = authenticate_user(request.POST.get('identifier', '').strip(), request.POST.get('password', ''))
        if user and user.get('role') == role:
            login_session(request, user)
            messages.success(request, f"Welcome back, {user.get('full_name')}!")
            return redirect('accounts:dashboard')
        messages.error(request, f"Invalid {role} UID, email, or password.")
    return render(request, f'accounts/login_{role}.html', recaptcha_context)


@require_http_methods(["GET"])
def verification_pending_view(request):
    if not request.session.get('lpu_user_id'):
        return redirect('accounts:login')
    if request.session.get('lpu_id_verification_status') != 'pending':
        return redirect('accounts:dashboard')
    return render(request, 'accounts/verification_pending.html', {
        'user': get_current_user(request),
    })


@require_http_methods(["GET", "POST"])
def forgot_password_view(request):
    stage = 'identify'
    user = None
    if request.method == 'GET':
        request.session.pop('password_reset_user_id', None)
        request.session.pop('password_reset_verified', None)

    if request.method == 'POST':
        stage = request.POST.get('stage', 'identify')

        if stage == 'identify':
            request.session.pop('password_reset_user_id', None)
            request.session.pop('password_reset_verified', None)
            identifier = request.POST.get('identifier', '').strip()
            user = find_user_by_identifier(identifier)
            if not user:
                messages.error(request, "No recovery question is available for that account.")
            elif not user.get('active', True):
                messages.error(request, "This account is inactive. Please contact an administrator.")
            elif user.get('role') == 'staff':
                request.session['password_reset_user_id'] = str(user['_id'])
                stage = 'staff_verify'
            elif user.get('role') == 'admin':
                request.session['password_reset_user_id'] = str(user['_id'])
                stage = 'admin_verify'
            elif not user.get('recovery_answer_hash') or not user.get('recovery_question'):
                messages.error(request, "No recovery question is available for that account.")
            else:
                request.session['password_reset_user_id'] = str(user['_id'])
                stage = 'answer'

        elif stage == 'staff_verify':
            user_id = request.session.get('password_reset_user_id')
            user = get_user_by_id(user_id) if user_id else None
            submitted_name = request.POST.get('full_name', '')
            submitted_email = request.POST.get('email', '')
            recorded_email = user.get('email', '') if user else ''
            email_has_whitespace = any(character.isspace() for character in submitted_email)
            if (
                user and user.get('role') == 'staff' and user.get('active', True)
                and submitted_name == user.get('full_name', '')
                and not email_has_whitespace
                and submitted_email.casefold() == recorded_email.casefold()
            ):
                request.session['password_reset_verified'] = True
                stage = 'password'
            else:
                messages.error(
                    request,
                    "The staff name and email must exactly match the administrator's record.",
                )
                stage = 'staff_verify'

        elif stage == 'admin_verify':
            user_id = request.session.get('password_reset_user_id')
            user = get_user_by_id(user_id) if user_id else None
            submitted_emails = [
                ''.join(request.POST.get(field, '').split()).casefold()
                for field in ('email', 'confirm_email')
            ]
            recorded_email = ''.join(
                (user.get('email', '') if user else '').split()
            ).casefold()
            if (
                user and user.get('role') == 'admin' and user.get('active', True)
                and recorded_email and submitted_emails[0] == recorded_email
                and submitted_emails[1] == recorded_email
            ):
                request.session['password_reset_verified'] = True
                stage = 'password'
            else:
                messages.error(request, "Enter the administrator account email correctly in both fields.")
                stage = 'admin_verify'

        elif stage == 'answer':
            user_id = request.session.get('password_reset_user_id')
            user = get_user_by_id(user_id) if user_id else None
            if (user and user.get('role') != 'staff' and user.get('active', True)
                    and verify_recovery_answer(
                user, request.POST.get('recovery_answer', '')
            )):
                request.session['password_reset_verified'] = True
                stage = 'password'
            else:
                request.session.pop('password_reset_user_id', None)
                request.session.pop('password_reset_verified', None)
                messages.error(request, "The recovery answer could not be verified. Start again.")

        elif stage == 'password':
            user_id = request.session.get('password_reset_user_id')
            user = get_user_by_id(user_id) if user_id else None
            password = request.POST.get('password', '')
            confirm = request.POST.get('confirm_password', '')
            if not request.session.get('password_reset_verified') or not user or not user.get('active', True):
                request.session.pop('password_reset_user_id', None)
                request.session.pop('password_reset_verified', None)
                stage = 'identify'
                messages.error(request, "Verify your account before changing the password.")
            elif len(password) < 6:
                stage = 'password'
                messages.error(request, "Password must be at least 6 characters.")
            elif password != confirm:
                stage = 'password'
                messages.error(request, "Passwords do not match.")
            else:
                set_user_password(user_id, password)
                request.session.pop('password_reset_user_id', None)
                request.session.pop('password_reset_verified', None)
                messages.success(request, "Your password has been changed. Please sign in.")
                return redirect('accounts:login')

    if stage in ('answer', 'staff_verify', 'admin_verify', 'password') and user is None:
        user_id = request.session.get('password_reset_user_id')
        user = get_user_by_id(user_id) if user_id else None
    if not user and stage != 'identify':
        stage = 'identify'
    return render(request, 'accounts/forgot_password.html', {
        'stage': stage,
        'recovery_question': user.get('recovery_question', '') if user else '',
        'identifier': request.POST.get('identifier', ''),
        'is_staff_reset': stage == 'staff_verify',
    })


def logout_view(request):
    logout_session(request)
    messages.info(request, "You've been logged out.")
    return redirect('accounts:login')


@login_required_mongo
@role_required('student', 'staff', 'admin')
@require_http_methods(["GET", "POST"])
def profile_view(request):
    user_id = request.session.get('lpu_user_id')
    user = get_user_by_id(user_id)
    if not user:
        logout_session(request)
        messages.warning(request, "Please sign in again to manage your profile.")
        return redirect('accounts:login')
    for field in ('department', 'designation', 'phone'):
        user.setdefault(field, '')
    profile_keys = (
        'address', 'city', 'state', 'postal_code', 'linkedin_url',
        'github_url', 'instagram_url', 'website_url',
    )
    keep_posted_profile_fields = (
        request.method == 'POST'
        and request.POST.get('action') == 'update_details'
    )
    profile_fields = {
        key: request.POST.get(key, user.get(key, ''))
        if keep_posted_profile_fields else user.get(key, '')
        for key in profile_keys
    }
    try:
        profile = get_student_profile(user_id) if user.get('role') == 'student' else {}
    except PyMongoError:
        logger.exception('Could not load profile details for account %s', user_id)
        profile = {}
        messages.warning(request, 'Some student profile details are temporarily unavailable.')
    if not isinstance(profile, dict):
        profile = {}
    id_card = profile.get('id_card')
    profile['id_card'] = id_card if isinstance(id_card, dict) else {}
    has_verified_id_card = bool(
        user.get('role') == 'student' and profile['id_card'].get('public_id')
    )
    action = request.POST.get('action', '')

    if request.method == 'POST' and action == 'update_details':
        full_name = request.POST.get('full_name', '').strip()
        email = request.POST.get('email', '').strip()
        department = request.POST.get('department', '').strip()
        year = request.POST.get('year', '').strip()
        designation = request.POST.get('designation', '').strip()
        phone = request.POST.get('phone', '').strip()
        address = request.POST.get('address', '').strip()
        city = request.POST.get('city', '').strip()
        state = request.POST.get('state', '').strip()
        postal_code = request.POST.get('postal_code', '').strip()
        linkedin_url = request.POST.get('linkedin_url', '').strip()
        github_url = request.POST.get('github_url', '').strip()
        instagram_url = request.POST.get('instagram_url', '').strip()
        website_url = request.POST.get('website_url', '').strip()
        try:
            validate_email(email)
        except ValidationError:
            messages.error(request, "Enter a valid email address.")
        else:
            if not full_name:
                messages.error(request, "Full name is required.")
            else:
                profile_field_values = (
                    address, city, state, postal_code, linkedin_url, github_url,
                    instagram_url, website_url,
                )
                if any(name in request.POST for name in (
                    'address', 'city', 'state', 'postal_code', 'linkedin_url',
                    'github_url', 'instagram_url', 'website_url',
                )):
                    updated, error = update_account_details(
                        user_id, full_name, email, department, year, designation,
                        phone, *profile_field_values,
                    )
                else:
                    updated, error = update_account_details(
                        user_id, full_name, email, department, year, designation, phone,
                    )
                if error:
                    messages.error(request, error)
                else:
                    request.session['lpu_user_name'] = full_name
                    messages.success(request, "Your profile details have been updated.")
                    return redirect('accounts:profile')

    elif request.method == 'POST' and action == 'update_photo':
        try:
            image = save_profile_image(request.FILES.get('profile_image'))
        except ProfileImageUploadError as error:
            messages.error(request, str(error))
        else:
            old_image = {
                'profile_image_path': user.get('profile_image_path'),
                'profile_image_public_id': user.get('profile_image_public_id'),
            }
            if not update_profile_image(user_id, image):
                delete_profile_image(image)
                messages.error(request, "Your profile photo could not be saved.")
            else:
                request.session['lpu_user_image'] = image['url']
                delete_profile_image(old_image)
                messages.success(request, "Your profile photo has been updated.")
                return redirect('accounts:profile')

    elif request.method == 'POST' and action == 'change_password':
        current_password = request.POST.get('current_password', '')
        new_password = request.POST.get('new_password', '')
        confirm_password = request.POST.get('confirm_password', '')
        if not verify_current_password(user, current_password):
            messages.error(request, "Your current password is incorrect.")
        elif len(new_password) < 6:
            messages.error(request, "New password must be at least 6 characters.")
        elif new_password != confirm_password:
            messages.error(request, "New passwords do not match.")
        else:
            set_user_password(user_id, new_password)
            messages.success(request, "Your password has been changed.")
            return redirect('accounts:profile')

    elif request.method == 'POST' and action == 'delete_account':
        if user.get('role') == 'admin':
            messages.error(request, "Administrator accounts cannot be deleted from this page.")
        elif request.POST.get('confirmation', '').strip() != 'DELETE':
            messages.error(request, "Type DELETE to confirm account deletion.")
        else:
            password = request.POST.get('delete_password', '')
            if not verify_current_password(user, password):
                deleted_user = None
            else:
                card = (profile or {}).get('id_card') or {}
                try:
                    delete_identity_card(card)
                except IdentityCardStorageError:
                    logger.exception('Could not remove ID card for account %s', user_id)
                    messages.error(request, "The ID card could not be removed from Cloudinary; your account was not deleted.")
                    return render(request, 'accounts/profile.html', {
                        'user': user,
                        'profile': profile,
                        'has_verified_id_card': has_verified_id_card,
                        'profile_fields': profile_fields,
                        'form_data': {},
                    })
                deleted_user = delete_account(user_id, password)
            if not deleted_user:
                messages.error(request, "The password is incorrect; your account was not deleted.")
            else:
                logout_session(request)
                messages.success(request, "Your account has been deleted.")
                return redirect('accounts:home')

    return render(request, 'accounts/profile.html', {
        'user': user,
        'profile': profile,
        'has_verified_id_card': has_verified_id_card,
        'profile_fields': profile_fields,
        'form_data': request.POST if action == 'update_details' else {},
    })


@login_required_mongo
@require_http_methods(["GET"])
def download_id_card(request, user_id=None):
    role = request.session.get('lpu_user_role')
    current_user_id = request.session.get('lpu_user_id')
    if user_id is None:
        if role != 'student':
            return JsonResponse({'error': 'ID card not found.'}, status=404)
        user_id = current_user_id
    elif role not in ('admin', 'staff'):
        return JsonResponse({'error': 'You do not have permission to view this ID card.'}, status=403)

    if user_id != current_user_id and role == 'staff':
        student = get_user_by_id(user_id)
        if (
            not student
            or student.get('role') != 'student'
            or student.get('id_verification_status') != 'pending'
        ):
            return JsonResponse({'error': 'You do not have permission to view this ID card.'}, status=403)

    profile = get_student_profile(user_id)
    if not profile or not profile.get('id_card'):
        return JsonResponse({'error': 'ID card not found.'}, status=404)
    try:
        url = identity_card_download_url(profile['id_card'])
    except IdentityCardStorageError:
        logger.exception('Could not create Cloudinary ID-card URL for user %s', user_id)
        return JsonResponse({'error': 'The ID card is temporarily unavailable.'}, status=503)
    return redirect(url)


@login_required_mongo
@require_http_methods(["POST"])
def upload_profile_photo(request):
    user_id = request.session.get('lpu_user_id')
    user = get_user_by_id(user_id)
    if not user:
        logout_session(request)
        messages.warning(request, "Please sign in again to update your photo.")
        return redirect('accounts:login')

    try:
        new_image = save_profile_image(request.FILES.get('profile_image'))
    except ProfileImageUploadError as error:
        messages.error(request, str(error))
        return redirect('accounts:profile')

    try:
        updated = update_profile_image(user_id, new_image)
    except PyMongoError:
        delete_profile_image(new_image)
        logger.exception('Failed to save profile image metadata for user %s', user_id)
        messages.error(request, "Your photo could not be saved. Please try again.")
        return redirect('accounts:profile')

    if not updated:
        delete_profile_image(new_image)
        logout_session(request)
        messages.warning(request, "Please sign in again to update your photo.")
        return redirect('accounts:login')

    old_image = {
        'profile_image_path': user.get('profile_image_path'),
        'profile_image_public_id': user.get('profile_image_public_id'),
    }
    delete_profile_image(old_image)
    request.session['lpu_user_image'] = new_image['url']
    messages.success(request, "Your profile photo has been updated.")
    return redirect('accounts:profile')


# ============================================================
#  DASHBOARD ROUTER
# ============================================================
@login_required_mongo
def dashboard_view(request):
    role = request.session.get('lpu_user_role', 'student')
    if role == 'admin':
        return redirect('accounts:admin_dashboard')
    elif role == 'staff':
        return redirect('accounts:staff_dashboard')
    return redirect('accounts:student_dashboard')


# ============================================================
#  STUDENT DASHBOARD
# ============================================================
@login_required_mongo
@role_required('student')
def student_dashboard(request):
    user = get_current_user(request)
    if not user:
        logout_session(request)
        messages.warning(request, "Your session has expired. Please sign in again.")
        return redirect('accounts:login')

    profile = get_student_profile(request.session.get('lpu_user_id'))
    from core.mongo import incidents, ideas, problems
    from core.utils import serialize_doc, serialize_list, to_object_id
    profile = serialize_doc(profile)
    user_id = to_object_id(request.session.get('lpu_user_id'))
    from .notification_services import inbox_for_user
    latest_notifications, unread_notifications = inbox_for_user(user['id'], limit=5)
    latest_notifications = serialize_list(latest_notifications)
    stats = {
        'my_reports': problems().count_documents({'reported_by': user_id}) if user_id else 0,
        'affected_confirmations': 0,
        'my_ideas': ideas().count_documents({'author_id': user_id}) if user_id else 0,
        'open_emergencies': incidents().count_documents({
            'reported_by': user_id,
            'status': {'$nin': ['resolved', 'false_alarm']},
        }) if user_id else 0,
    }
    return render(request, 'accounts/dashboard_student.html', {
        'user': user, 'profile': profile, 'stats': stats,
        'latest_notifications': latest_notifications,
        'unread_notifications': unread_notifications,
    })


@login_required_mongo
@role_required('student')
@require_http_methods(["GET", "POST"])
def student_calculators_view(request):
    context = {
        'active_calculator': 'attendance',
        'attendance_values': {},
        'course_rows': [{
            'name': '',
            'credits': '',
            'marks': '',
            'type': 'graded',
        }],
        'gpa_mode': 'tgpa',
        'previous_gpa': '',
        'previous_credits': '',
    }
    if request.method == 'POST':
        calculator_type = request.POST.get('calculator_type', '')
        if calculator_type == 'attendance':
            context['active_calculator'] = 'attendance'
            context['attendance_values'] = {
                'total_classes': request.POST.get('total_classes', ''),
                'classes_attended': request.POST.get('classes_attended', ''),
                'classes_remaining': request.POST.get('classes_remaining', ''),
            }
            try:
                context['attendance_result'] = calculate_attendance(
                    context['attendance_values']['total_classes'],
                    context['attendance_values']['classes_attended'],
                    context['attendance_values']['classes_remaining'],
                )
            except CalculatorInputError as error:
                context['attendance_error'] = str(error)
        elif calculator_type == 'gpa':
            context['active_calculator'] = 'gpa'
            context['gpa_mode'] = request.POST.get('gpa_mode', 'tgpa')
            context['previous_gpa'] = request.POST.get('previous_gpa', '')
            context['previous_credits'] = request.POST.get('previous_credits', '')
            names = request.POST.getlist('course_name')
            credits = request.POST.getlist('course_credits')
            marks = request.POST.getlist('course_marks')
            types = request.POST.getlist('course_type')
            context['course_rows'] = [
                {
                    'name': name,
                    'credits': credit,
                    'marks': mark,
                    'type': course_type,
                }
                for name, credit, mark, course_type in zip(names, credits, marks, types)
            ] or context['course_rows']
            try:
                if context['gpa_mode'] not in {'tgpa', 'cgpa'}:
                    raise CalculatorInputError('Choose TGPA or CGPA.')
                context['gpa_result'] = calculate_gpa(
                    names,
                    credits,
                    marks,
                    types,
                    cumulative=context['gpa_mode'] == 'cgpa',
                    previous_gpa=context['previous_gpa'],
                    previous_credits=context['previous_credits'],
                )
            except CalculatorInputError as error:
                context['gpa_error'] = str(error)
        else:
            context['active_calculator'] = 'attendance'
            context['attendance_error'] = 'Choose a calculator and try again.'
    return render(request, 'accounts/student_calculators.html', context)


# ============================================================
#  STAFF DASHBOARD
# ============================================================
def dashboard_slide_context():
    """Remove expired Cloudinary images and build the dashboard gallery."""
    from core.utils import serialize_list

    collection = dashboard_slides()
    now = timezone.now()
    expired = list(collection.find({'expires_at': {'$lte': now}}))
    for slide in expired:
        if delete_dashboard_slide(slide):
            collection.delete_one({'_id': slide['_id']})

    uploaded = list(collection.find({
        '$or': [{'expires_at': {'$exists': False}}, {'expires_at': {'$gt': now}}],
    }).sort('created_at', 1))
    slides = [
        {'url': slide['url'], 'uploaded': True, 'id': str(slide['_id']),
         'expires_at': slide.get('expires_at')}
        for slide in uploaded
    ]
    slides.extend(
        {'static_path': path, 'uploaded': False}
        for path in STATIC_DASHBOARD_SLIDES[len(slides):]
    )
    slide_interval = 5
    for index, slide in enumerate(slides):
        slide['delay_seconds'] = index * slide_interval
    uploaded_display = serialize_list(uploaded)
    expiries = []
    for slide in uploaded_display:
        expiry = slide.get('expires_at')
        if expiry:
            parsed_expiry = parse_datetime(expiry)
            if parsed_expiry:
                if timezone.is_naive(parsed_expiry):
                    # PyMongo decodes BSON dates as naive UTC datetimes by default.
                    parsed_expiry = timezone.make_aware(parsed_expiry, datetime_timezone.utc)
                parsed_expiry = timezone.localtime(parsed_expiry)
                slide['expires_at_display'] = parsed_expiry.strftime('%b %d, %Y, %I:%M %p')
                expiries.append(parsed_expiry)
            else:
                slide['expires_at_display'] = expiry
    next_expiry_ms = int(min(expiries).timestamp() * 1000) if expiries else None
    return {
        'dashboard_slides': slides,
        'dashboard_slide_duration': max(len(slides), 1) * slide_interval,
        'dashboard_next_expiry_ms': next_expiry_ms,
        'uploaded_dashboard_slides': uploaded_display,
    }


@login_required_mongo
@role_required('staff', 'admin')
@require_http_methods(["POST"])
def manage_dashboard_slides(request):
    from core.utils import to_object_id

    collection = dashboard_slides()
    action = request.POST.get('action')
    if action == 'upload':
        expires_at = None
        raw_expiry = request.POST.get('expires_at', '').strip()
        if raw_expiry:
            expires_at = parse_datetime(raw_expiry)
            if not expires_at:
                messages.error(request, 'Choose a valid scheduled removal date and time.')
                return _dashboard_slides_redirect(request)
            if timezone.is_naive(expires_at):
                expires_at = timezone.make_aware(expires_at, timezone.get_current_timezone())
            if expires_at <= timezone.now():
                messages.error(request, 'Scheduled removal must be in the future.')
                return _dashboard_slides_redirect(request)
        try:
            image = save_dashboard_slide(request.FILES.get('image'))
            record = {
                **image,
                'created_at': timezone.now(),
                'created_by': request.session.get('lpu_user_id'),
            }
            if expires_at:
                record['expires_at'] = expires_at
            try:
                collection.insert_one(record)
            except Exception:
                delete_dashboard_slide(image)
                raise
            messages.success(request, 'Dashboard image uploaded and added to the slideshow.')
        except DashboardSlideError as error:
            messages.error(request, str(error))
        except Exception:
            logger.exception('Could not save dashboard slide record')
            messages.error(request, 'The image upload could not be saved. Please try again.')
    elif action == 'delete':
        slide_id = to_object_id(request.POST.get('slide_id', ''))
        slide = collection.find_one({'_id': slide_id}) if slide_id else None
        if not slide:
            messages.error(request, 'That dashboard image could not be found.')
        elif not delete_dashboard_slide(slide):
            messages.error(request, 'Cloudinary could not delete the image. Please try again.')
        else:
            collection.delete_one({'_id': slide['_id']})
            messages.success(request, 'Dashboard image deleted; the static slide is back in rotation.')
    else:
        messages.error(request, 'Choose an upload or delete action.')
    return _dashboard_slides_redirect(request)


def _dashboard_slides_redirect(request):
    return redirect('accounts:admin_dashboard' if request.session.get('lpu_user_role') == 'admin'
                    else 'accounts:staff_dashboard')


@login_required_mongo
@role_required('staff', 'admin')
def staff_dashboard(request):
    user = get_current_user(request)
    from core.mongo import problems
    from core.utils import serialize_list, to_object_id
    from .notification_services import inbox_for_user
    latest_notifications, unread_notifications = inbox_for_user(user['id'], limit=5)
    staff_id = to_object_id(user['id'])
    stats = {
        'assigned_to_me': problems().count_documents({'assigned_to': staff_id}) if staff_id else 0,
        'in_progress': problems().count_documents({'status': 'in_progress'}) ,
        'resolved_today': problems().count_documents({
            'status': 'resolved',
            'updated_at': {'$gte': datetime.utcnow().replace(hour=0, minute=0, second=0, microsecond=0)},
        }),
        'pending_ack': problems().count_documents({'status': 'submitted'}),
    }
    return render(request, 'accounts/dashboard_staff.html', {
        'user': user, 'stats': stats,
        'latest_notifications': serialize_list(latest_notifications),
        'unread_notifications': unread_notifications,
        **dashboard_slide_context(),
    })


# ============================================================
#  ADMIN DASHBOARD + STAFF MANAGEMENT
# ============================================================
@login_required_mongo
@role_required('admin')
def admin_dashboard(request):
    user = get_current_user(request)
    staff_list = list_staff()
    student_count = users().count_documents({'role': 'student'})
    admin_count = users().count_documents({'role': 'admin'})

    from core.mongo import ideas, problems
    from core.utils import serialize_list
    from .notification_services import inbox_for_user
    latest_notifications, unread_notifications = inbox_for_user(user['id'], limit=5)
    from crisis.services import crisis_stats
    crisis_st = crisis_stats()

    stats = {
        'total_problems': problems().count_documents({}),
        'open_problems': problems().count_documents({
            'status': {'$in': ['submitted', 'acknowledged', 'in_progress', 'waiting']},
        }),
        'total_ideas': ideas().count_documents({}),
        'active_emergencies': crisis_st.get('total_open', 0),
        'total_users': users().count_documents({}),
        'total_students': student_count,
        'total_staff': len(staff_list),
        'total_admins': admin_count,
        'crisis_mode': crisis_st.get('crisis_mode', False),   # ← ADD
    }
    return render(request, 'accounts/dashboard_admin.html', {
        'user': user,
        'stats': stats,
        'staff_list': serialize_list(staff_list),
        'crisis_stats': crisis_st,
        'latest_notifications': serialize_list(latest_notifications),
        'unread_notifications': unread_notifications,
        **dashboard_slide_context(),
    })


@login_required_mongo
@role_required('admin')
@require_http_methods(["GET", "POST"])
def admin_create_admin(request):
    if request.method == 'POST':
        email = request.POST.get('email', '').strip()
        password = request.POST.get('password', '')
        confirm_password = request.POST.get('confirm_password', '')
        full_name = request.POST.get('full_name', '').strip()
        try:
            validate_email(email)
        except ValidationError:
            messages.error(request, "Enter a valid email address.")
        else:
            if not full_name or len(full_name) > 120:
                messages.error(request, "Enter a full name of 1 to 120 characters.")
            elif len(email) > 254:
                messages.error(request, "Email addresses must be 254 characters or fewer.")
            elif password != confirm_password:
                messages.error(request, "Passwords do not match.")
            else:
                try:
                    admin, error = create_admin_account(
                        email, password, full_name,
                        request.session.get('lpu_user_id', ''),
                    )
                except PyMongoError:
                    logger.exception('Could not create an administrator account')
                    messages.error(request, "The administrator account could not be created.")
                else:
                    if error:
                        messages.error(request, error)
                    else:
                        messages.success(
                            request,
                            f"Administrator account created for {admin['full_name']}.",
                        )
                        return redirect('accounts:admin_list_admins')
    return render(request, 'accounts/admin_create_admin.html')


@login_required_mongo
@role_required('admin')
def admin_list_admins(request):
    from core.utils import serialize_list
    query = (request.GET.get('q') or '').strip().casefold()
    admins = list_admins()
    if query:
        admins = [
            item for item in admins
            if query in item.get('full_name', '').casefold()
            or query in item.get('email', '').casefold()
        ]
    return render(request, 'accounts/admin_list_admins.html', {
        'user': get_current_user(request),
        'admin_list': serialize_list(admins),
        'search_query': request.GET.get('q', ''),
    })


@login_required_mongo
@role_required('admin')
@require_http_methods(['POST'])
def admin_delete_admin(request, user_id):
    target = get_user_by_id(user_id)
    actor_id = request.session.get('lpu_user_id', '')
    if not target or target.get('role') != 'admin':
        messages.error(request, 'Administrator account not found.')
    elif str(target.get('_id')) == actor_id:
        messages.error(request, 'You cannot delete the administrator account currently signed in.')
    elif target.get('email', '').casefold() == 'syedsunnygalibbasha786@gmail.com':
        messages.error(request, 'The primary recovery administrator account cannot be deleted.')
    elif request.POST.get('confirmation', '').strip() != 'DELETE':
        messages.error(request, 'Type DELETE to confirm administrator account deletion.')
    elif not delete_account(user_id, request.POST.get('password', '')):
        messages.error(request, 'The password is incorrect; the administrator account was not deleted.')
    else:
        messages.success(request, f"Administrator account for {target.get('full_name', target.get('email'))} deleted.")
    return redirect('accounts:admin_list_admins')


@login_required_mongo
@role_required('admin')
@require_http_methods(["GET", "POST"])
def admin_create_staff(request):
    if request.method == 'POST':
        email = request.POST.get('email', '').strip()
        staff_uid = request.POST.get('staff_uid', '').strip()
        password = request.POST.get('password', '')
        full_name = request.POST.get('full_name', '').strip()
        department = request.POST.get('department', '').strip()
        designation = request.POST.get('designation', '').strip()
        phone = request.POST.get('phone', '').strip()

        if not all([email, staff_uid, password, full_name]):
            messages.error(request, "Name, email, staff UID and password are required.")
        else:
            user, err = create_staff(
                email=email, password=password, full_name=full_name,
                staff_uid=staff_uid,
                department=department, designation=designation, phone=phone,
            )
            if err:
                messages.error(request, err)
            else:
                messages.success(request, f"Staff account created for {full_name}.")
                return redirect('accounts:admin_dashboard')

    return render(request, 'accounts/admin_create_staff.html', {
        'form_data': request.POST if request.method == 'POST' else {},
    })


@login_required_mongo
@role_required('admin')
def admin_list_staff(request):
    from core.utils import serialize_list
    query = (request.GET.get('q') or '').strip().casefold()
    staff_list = list_staff()
    if query:
        staff_list = [item for item in staff_list if query in item.get('full_name', '').casefold() or query in item.get('email', '').casefold() or query in item.get('department', '').casefold()]
    return render(request, 'accounts/admin_list_staff.html', {
        'user': get_current_user(request),
        'staff_list': serialize_list(staff_list), 'search_query': request.GET.get('q', ''),
    })


@login_required_mongo
@role_required('admin', 'staff')
def admin_list_students(request):
    from core.utils import serialize_list
    students = list_students()
    query = (request.GET.get('q') or '').strip().casefold()
    for student in students:
        profile = get_student_profile(str(student['_id'])) or {}
        student.update({
            'registration_number': profile.get('registration_number', ''),
            'department': profile.get('department', ''),
            'year': profile.get('year', ''),
            'has_id_card': bool((profile.get('id_card') or {}).get('public_id')),
            'id_verification_status': student.get(
                'id_verification_status', 'verified',
            ),
        })
    if query:
        students = [item for item in students if any(query in str(item.get(key, '')).casefold() for key in ('full_name', 'email', 'registration_number', 'department'))]
    return render(request, 'accounts/admin_list_students.html', {
        'user': get_current_user(request),
        'students': serialize_list(students),
        'search_query': request.GET.get('q', ''),
    })


@login_required_mongo
@role_required('admin', 'staff')
@require_http_methods(['POST'])
def set_account_suspension(request, user_id):
    target = get_user_by_id(user_id)
    actor_role = request.session.get('lpu_user_role')
    if not target or target.get('role') not in (('student', 'staff') if actor_role == 'admin' else ('student',)):
        messages.error(request, "You don't have permission to suspend that account.")
        return redirect('accounts:admin_list_students' if actor_role == 'staff' or (target and target.get('role') == 'student') else 'accounts:admin_list_staff')
    active = request.POST.get('active') == 'true'
    users().update_one({'_id': target['_id']}, {'$set': {'active': active}})
    messages.success(request, 'Account reactivated.' if active else 'Account suspended.')
    if target.get('role') == 'student':
        return redirect('accounts:admin_list_students')
    return redirect('accounts:admin_list_staff')


@login_required_mongo
@role_required('staff', 'admin')
def staff_student_verification_queue(request):
    from core.utils import serialize_list
    students = list_pending_students()
    for student in students:
        profile = get_student_profile(str(student['_id'])) or {}
        student.update({
            'registration_number': profile.get('registration_number', ''),
            'has_id_card': bool((profile.get('id_card') or {}).get('public_id')),
        })
    return render(request, 'accounts/staff_verification_queue.html', {
        'user': get_current_user(request),
        'students': serialize_list(students),
    })


@login_required_mongo
@role_required('staff', 'admin')
@require_http_methods(["POST"])
def admin_approve_student(request, user_id):
    if not approve_student_verification(
        user_id, request.session.get('lpu_user_id'),
    ):
        messages.error(
            request,
            "The pending student or stored ID card could not be found.",
        )
    else:
        messages.success(
            request,
            "Student ID card approved. They can access their account after signing in again.",
        )
    return redirect('accounts:admin_list_students')
