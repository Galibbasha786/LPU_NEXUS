# accounts/mongo_auth.py
import re
import logging
from django.contrib.auth.hashers import make_password, check_password
from pymongo.errors import DuplicateKeyError, PyMongoError
from core.mongo import users, student_profiles
from core.utils import now, to_object_id


# The seeded administrator is retained as the initial recovery account.
FIXED_ADMIN_EMAIL = "syedsunnygalibbasha786@gmail.com"
logger = logging.getLogger(__name__)


def create_student(email, password, full_name, registration_number,
                   department='', year='', id_card=None,
                   recovery_question='', recovery_answer='',
                   id_verification_status='verified'):
    """Self-registration path. Role is forced to 'student'."""
    email = email.strip().lower()

    if users().find_one({'email': email}):
        return None, "Email already registered."

    registration_number = registration_number.strip()
    if student_profiles().find_one({'registration_number': registration_number}):
        return None, "This LPU registration number is already registered."

    if len(password) < 6:
        return None, "Password must be at least 6 characters."

    if not registration_number:
        return None, "LPU registration number is required."

    user_doc = {
        'email': email,
        'password_hash': make_password(password),
        'full_name': full_name.strip(),
        'role': 'student',
        'active': True,
        'id_verification_status': id_verification_status,
        'recovery_question': recovery_question,
        'recovery_answer_hash': make_password(recovery_answer.strip().casefold()),
        'created_at': now(),
        'updated_at': now(),
    }
    result = None
    try:
        result = users().insert_one(user_doc)
        profile_doc = {
            'user_id': result.inserted_id,
            'registration_number': registration_number.strip(),
            'department': department.strip(),
            'year': year.strip(),
            'created_at': now(),
        }
        if id_card:
            profile_doc['id_card'] = id_card
        student_profiles().insert_one(profile_doc)
    except PyMongoError:
        if result:
            try:
                users().delete_one({'_id': result.inserted_id})
            except PyMongoError:
                logger.exception('Could not roll back student after profile creation failed')
        raise

    user_doc['_id'] = result.inserted_id
    return user_doc, None


def create_staff(email, password, full_name, staff_uid, department='',
                 designation='', phone=''):
    """Admin-only path. Role is forced to 'staff'."""
    email = email.strip().lower()
    staff_uid = staff_uid.strip()

    if users().find_one({'email': email}):
        return None, "Email already registered."

    if not re.fullmatch(r'[0-9]{5}', staff_uid):
        return None, "Staff UID must contain exactly 5 digits."

    if users().find_one({'staff_uid': staff_uid}):
        return None, "This staff UID is already in use."

    if len(password) < 6:
        return None, "Password must be at least 6 characters."

    user_doc = {
        'email': email,
        'password_hash': make_password(password),
        'full_name': full_name.strip(),
        'role': 'staff',
        'staff_uid': staff_uid,
        'active': True,
        'department': department.strip(),
        'designation': designation.strip(),
        'phone': phone.strip(),
        'created_by_admin': True,
        'created_at': now(),
        'updated_at': now(),
    }
    try:
        result = users().insert_one(user_doc)
    except DuplicateKeyError:
        if users().find_one({'staff_uid': staff_uid}):
            return None, "This staff UID is already in use."
        if users().find_one({'email': email}):
            return None, "Email already registered."
        raise
    user_doc['_id'] = result.inserted_id
    return user_doc, None


def create_admin_if_missing(password='admin123'):
    """Ensure the initial seeded administrator exists."""
    if users().find_one({'email': FIXED_ADMIN_EMAIL}):
        return None
    user_doc = {
        'email': FIXED_ADMIN_EMAIL,
        'password_hash': make_password(password),
        'full_name': 'Syed Sunny Galib Basha',
        'role': 'admin',
        'active': True,
        'created_at': now(),
        'updated_at': now(),
    }
    users().insert_one(user_doc)
    return user_doc


def create_admin_account(email, password, full_name, created_by_admin_id):
    """Create an additional administrator from the admin management screen."""
    email = email.strip().lower()
    if users().find_one({'email': email}):
        return None, "Email already registered."
    if len(password) < 6:
        return None, "Password must be at least 6 characters."
    user_doc = {
        'email': email,
        'password_hash': make_password(password),
        'full_name': full_name.strip(),
        'role': 'admin',
        'active': True,
        'created_by_admin_id': created_by_admin_id,
        'created_at': now(),
        'updated_at': now(),
    }
    result = users().insert_one(user_doc)
    user_doc['_id'] = result.inserted_id
    return user_doc, None


def find_user_by_identifier(identifier):
    identifier = identifier.strip().lower()
    if not identifier:
        return None

    if re.fullmatch(r'[0-9]{5}', identifier):
        staff_user = users().find_one({
            'role': 'staff',
            'staff_uid': identifier,
        })
        if staff_user:
            return staff_user

    profile = student_profiles().find_one({
        'registration_number': {'$regex': f'^{re.escape(identifier)}$', '$options': 'i'}
    })
    if profile:
        user = users().find_one({'_id': profile['user_id']})
        if user:
            return user

    user = users().find_one({'email': identifier})
    if user or '@' in identifier:
        return user

    return users().find_one({
        'email': {'$regex': f'^{re.escape(identifier)}@', '$options': 'i'}
    })


def authenticate_user(identifier, password):
    user = find_user_by_identifier(identifier)
    if not user:
        return None
    if not user.get('active', True):
        return None
    if not check_password(password, user['password_hash']):
        return None
    return user


def verify_recovery_answer(user, answer):
    answer_hash = user.get('recovery_answer_hash')
    return bool(answer_hash and check_password(answer.strip().casefold(), answer_hash))


def get_user_by_id(user_id):
    oid = to_object_id(user_id)
    if not oid:
        return None
    return users().find_one({'_id': oid})


def set_user_password(user_id, new_password):
    oid = to_object_id(user_id)
    users().update_one(
        {'_id': oid},
        {'$set': {
            'password_hash': make_password(new_password),
            'updated_at': now(),
        }}
    )


def verify_current_password(user, password):
    return bool(user and check_password(password, user.get('password_hash', '')))


def update_account_details(user_id, full_name, email, department='', year='',
                           designation='', phone='', address='', city='', state='',
                           postal_code='', linkedin_url='', github_url='',
                           instagram_url='', website_url=''):
    oid = to_object_id(user_id)
    if not oid:
        return False, 'Account could not be found.'

    email = email.strip().lower()
    if users().find_one({'email': email, '_id': {'$ne': oid}}):
        return False, 'That email address is already in use.'

    user = users().find_one({'_id': oid})
    if not user:
        return False, 'Account could not be found.'

    updates = {
        'full_name': full_name.strip(),
        'email': email,
        'address': address.strip(),
        'city': city.strip(),
        'state': state.strip(),
        'postal_code': postal_code.strip(),
        'linkedin_url': linkedin_url.strip(),
        'github_url': github_url.strip(),
        'instagram_url': instagram_url.strip(),
        'website_url': website_url.strip(),
        'updated_at': now(),
    }
    if user.get('role') == 'staff':
        updates.update({
            'department': department.strip(),
            'designation': designation.strip(),
            'phone': phone.strip(),
        })
    users().update_one({'_id': oid}, {'$set': updates})

    if user.get('role') == 'student':
        student_profiles().update_one(
            {'user_id': oid},
            {'$set': {
                'department': department.strip(),
                'year': year.strip(),
            }}
        )
    return True, None


def delete_account(user_id, password):
    oid = to_object_id(user_id)
    user = users().find_one({'_id': oid}) if oid else None
    if not verify_current_password(user, password):
        return None

    users().delete_one({'_id': oid})
    if user.get('role') == 'student':
        student_profiles().delete_one({'user_id': oid})
    return user


def get_student_profile(user_id):
    oid = to_object_id(user_id)
    if not oid:
        return None
    return student_profiles().find_one({'user_id': oid})


def update_profile_image(user_id, image):
    oid = to_object_id(user_id)
    if not oid:
        return False
    result = users().update_one(
        {'_id': oid},
        {'$set': {
            'profile_image_path': image['path'],
            'profile_image_url': image['url'],
            'profile_image_public_id': image['public_id'],
            'updated_at': now(),
        }},
    )
    return result.matched_count > 0


def list_staff():
    return list(users().find({'role': 'staff'}).sort('created_at', -1))


def list_admins():
    return list(
        users().find(
            {'role': 'admin'},
            {
                'email': 1,
                'full_name': 1,
                'created_at': 1,
                'active': 1,
                'created_by_admin_id': 1,
            },
        ).sort('created_at', -1)
    )


def list_students():
    return list(users().find({'role': 'student'}).sort('created_at', -1))


def list_pending_students():
    return list(
        users().find({
            'role': 'student',
            'id_verification_status': 'pending',
        }).sort('created_at', -1)
    )


def approve_student_verification(user_id, reviewer_id):
    oid = to_object_id(user_id)
    reviewer_oid = to_object_id(reviewer_id)
    if not oid or not reviewer_oid:
        return False
    profile = student_profiles().find_one({
        'user_id': oid,
        'id_card.public_id': {'$exists': True},
    })
    if not profile:
        return False
    result = users().update_one(
        {
            '_id': oid,
            'role': 'student',
            'id_verification_status': 'pending',
        },
        {'$set': {
            'id_verification_status': 'verified',
            'id_verified_by': reviewer_oid,
            'id_verified_at': now(),
            'updated_at': now(),
        }},
    )
    return result.modified_count == 1
