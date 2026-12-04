from io import BytesIO
from decimal import Decimal
from unittest.mock import Mock, patch

from bson import ObjectId
from django.contrib.auth.hashers import make_password
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, TestCase, override_settings
from PIL import Image
import pymupdf

from .id_card_verification import (
	MAX_OCR_IMAGE_DIMENSION,
	_prepare_image,
	_extract_image_text,
	OCR_TIMEOUT_SECONDS,
	_run_image_ocr,
	normalize_id_text,
	registration_number_matches,
	verify_student_id_card,
)
from .mongo_auth import (
	approve_student_verification,
	create_admin_account,
	create_student,
	create_staff,
	find_user_by_identifier,
	list_admins,
	verify_recovery_answer,
)
from .student_calculators import (
	CalculatorInputError,
	calculate_attendance,
	calculate_gpa,
)


class AccountRecoveryTests(SimpleTestCase):
	@patch('accounts.mongo_auth.users')
	@patch('accounts.mongo_auth.student_profiles')
	def test_uid_resolves_to_student_account(self, student_profiles, users):
		profile_collection = student_profiles.return_value
		users_collection = users.return_value
		user = {'_id': 'user-id', 'email': 'student@lpu.in'}
		profile_collection.find_one.return_value = {'user_id': 'user-id'}
		users_collection.find_one.return_value = user

		result = find_user_by_identifier('  12345678  ')

		self.assertEqual(result, user)
		profile_collection.find_one.assert_called_once_with({
			'registration_number': {'$regex': '^12345678$', '$options': 'i'}
		})
		users_collection.find_one.assert_called_once_with({'_id': 'user-id'})

	@patch('accounts.mongo_auth.users')
	@patch('accounts.mongo_auth.student_profiles')
	def test_email_prefix_resolves_to_account(self, student_profiles, users):
		student_profiles.return_value.find_one.return_value = None
		users_collection = users.return_value
		user = {'_id': 'user-id', 'email': '12345678@lpu.in'}
		users_collection.find_one.side_effect = [None, user]

		result = find_user_by_identifier('12345678')

		self.assertEqual(result, user)
		self.assertEqual(users_collection.find_one.call_count, 2)
		self.assertEqual(users_collection.find_one.call_args.args[0]['email']['$regex'], '^12345678@')

	def test_blank_recovery_answer_is_verified_as_blank(self):
		user = {'recovery_answer_hash': make_password('')}

		self.assertTrue(verify_recovery_answer(user, ''))
		self.assertFalse(verify_recovery_answer(user, 'not blank'))

	def test_uid_matching_tolerates_ocr_digit_confusions_and_separated_groups(self):
		self.assertTrue(registration_number_matches('UID: 12B4 56Z8', '12845628'))
		self.assertFalse(registration_number_matches('UID: 12345679', '12345678'))


class StudentAccountCreationTests(SimpleTestCase):
	@patch('accounts.mongo_auth.student_profiles')
	@patch('accounts.mongo_auth.users')
	def test_registration_profile_does_not_store_verified_id_card(
		self, users, student_profiles
	):
		users.return_value.insert_one.return_value.inserted_id = ObjectId()
		users.return_value.find_one.return_value = None
		student_profiles.return_value.find_one.return_value = None

		user, error = create_student(
			'student@lpu.in', 'pass1234', 'Student Example', '12345678',
		)

		self.assertIsNone(error)
		self.assertIsNotNone(user)
		profile = student_profiles.return_value.insert_one.call_args.args[0]
		self.assertNotIn('id_card', profile)

	@patch('accounts.mongo_auth.users')
	@patch('accounts.mongo_auth.student_profiles')
	def test_admin_can_approve_only_student_with_a_stored_id_card(
		self, student_profiles, users,
	):
		student_id = ObjectId()
		reviewer_id = ObjectId()
		student_profiles.return_value.find_one.return_value = {
			'id_card': {'public_id': 'lpu_nexus/id_cards/student'},
		}
		users.return_value.update_one.return_value.modified_count = 1

		approved = approve_student_verification(
			str(student_id), str(reviewer_id),
		)

		self.assertTrue(approved)
		query = users.return_value.update_one.call_args.args[0]
		self.assertEqual(query['id_verification_status'], 'pending')
		updates = users.return_value.update_one.call_args.args[1]['$set']
		self.assertEqual(updates['id_verification_status'], 'verified')
		self.assertEqual(updates['id_verified_by'], reviewer_id)


class StaffAccountCreationTests(SimpleTestCase):
	@patch('accounts.mongo_auth.users')
	def test_create_staff_stores_five_digit_uid(self, users):
		collection = users.return_value
		collection.find_one.return_value = None
		collection.insert_one.return_value.inserted_id = ObjectId()

		staff, error = create_staff(
			' staff@lpu.in ', 'pass1234', 'Staff Member', '00123',
		)

		self.assertIsNone(error)
		self.assertEqual(staff['staff_uid'], '00123')
		document = collection.insert_one.call_args.args[0]
		self.assertEqual(document['staff_uid'], '00123')
		self.assertEqual(document['role'], 'staff')

	@patch('accounts.mongo_auth.users')
	def test_create_staff_rejects_non_five_digit_uid(self, users):
		staff, error = create_staff(
			'staff@lpu.in', 'pass1234', 'Staff Member', '1234',
		)

		self.assertIsNone(staff)
		self.assertEqual(error, 'Staff UID must contain exactly 5 digits.')
		users.return_value.insert_one.assert_not_called()

	@patch('accounts.mongo_auth.users')
	def test_create_staff_rejects_an_existing_uid(self, users):
		users.return_value.find_one.side_effect = [
			None,
			{'staff_uid': '00123'},
		]

		staff, error = create_staff(
			'staff@lpu.in', 'pass1234', 'Staff Member', '00123',
		)

		self.assertIsNone(staff)
		self.assertEqual(error, 'This staff UID is already in use.')
		users.return_value.insert_one.assert_not_called()

	@patch('accounts.mongo_auth.users')
	@patch('accounts.mongo_auth.student_profiles')
	def test_staff_uid_resolves_for_login(self, student_profiles, users):
		staff = {'_id': 'staff-id', 'role': 'staff', 'staff_uid': '00123'}
		users.return_value.find_one.return_value = staff

		result = find_user_by_identifier(' 00123 ')

		self.assertEqual(result, staff)
		users.return_value.find_one.assert_called_once_with({
			'role': 'staff',
			'staff_uid': '00123',
		})
		student_profiles.return_value.find_one.assert_not_called()

	@patch('accounts.mongo_auth.users')
	@patch('accounts.mongo_auth.student_profiles')
	def test_staff_email_resolves_for_login(self, student_profiles, users):
		staff = {'_id': 'staff-id', 'role': 'staff', 'email': 'staff@lpu.in'}
		users.return_value.find_one.return_value = staff

		result = find_user_by_identifier('staff@lpu.in')

		self.assertEqual(result, staff)
		users.return_value.find_one.assert_called_once_with({
			'email': 'staff@lpu.in',
		})
		student_profiles.return_value.find_one.assert_called_once()


class AdminAccountManagementTests(SimpleTestCase):
	@patch('accounts.mongo_auth.users')
	def test_create_admin_account_stores_admin_role_and_creator(self, users):
		collection = users.return_value
		collection.find_one.return_value = None
		collection.insert_one.return_value.inserted_id = ObjectId()

		admin, error = create_admin_account(
			' NewAdmin@lpu.in ', 'newpass123', 'New Admin', 'creator-id',
		)

		self.assertIsNone(error)
		self.assertEqual(admin['email'], 'newadmin@lpu.in')
		document = collection.insert_one.call_args.args[0]
		self.assertEqual(document['role'], 'admin')
		self.assertEqual(document['created_by_admin_id'], 'creator-id')
		self.assertNotEqual(document['password_hash'], 'newpass123')

	@patch('accounts.mongo_auth.users')
	def test_list_admins_excludes_password_and_recovery_fields(self, users):
		list_admins()

		collection = users.return_value
		query, projection = collection.find.call_args.args
		self.assertEqual(query, {'role': 'admin'})
		self.assertNotIn('password_hash', projection)
		self.assertNotIn('recovery_answer_hash', projection)
		self.assertEqual(projection['email'], 1)


class PasswordResetViewTests(TestCase):
    @patch('accounts.views.set_user_password')
    @patch('accounts.views.get_user_by_id')
    @patch('accounts.views.find_user_by_identifier')
    def test_admin_can_reset_password_with_email_entered_twice_without_spaces(
        self, find_user, get_user, set_password
    ):
        admin = {
            '_id': ObjectId(), 'role': 'admin', 'active': True,
            'email': 'admin@lpu.in',
        }
        find_user.return_value = admin
        get_user.return_value = admin

        response = self.client.post('/forgot-password/', {
            'stage': 'identify', 'identifier': 'admin@lpu.in',
        })
        self.assertContains(response, 'Enter your administrator account email in both fields')
        response = self.client.post('/forgot-password/', {
            'stage': 'admin_verify', 'email': ' Admin @lpu.in ',
            'confirm_email': 'admin@lpu.in',
        })
        self.assertContains(response, 'New password')
        response = self.client.post('/forgot-password/', {
            'stage': 'password', 'password': 'newpass123',
            'confirm_password': 'newpass123',
        })

        self.assertRedirects(response, '/login/', fetch_redirect_response=False)
        set_password.assert_called_once_with(str(admin['_id']), 'newpass123')

    @patch('accounts.views.get_user_by_id')
    @patch('accounts.views.find_user_by_identifier')
    def test_admin_reset_rejects_mismatched_email_entries(self, find_user, get_user):
        admin = {
            '_id': ObjectId(), 'role': 'admin', 'active': True,
            'email': 'admin@lpu.in',
        }
        find_user.return_value = admin
        get_user.return_value = admin
        self.client.post('/forgot-password/', {
            'stage': 'identify', 'identifier': 'admin@lpu.in',
        })

        response = self.client.post('/forgot-password/', {
            'stage': 'admin_verify', 'email': 'admin@lpu.in',
            'confirm_email': 'other@lpu.in',
        })

        self.assertContains(response, 'Enter the administrator account email correctly in both fields')
        self.assertNotIn('password_reset_verified', self.client.session)

    @patch('accounts.views.set_user_password')
    @patch('accounts.views.get_user_by_id')
    @patch('accounts.views.find_user_by_identifier')
    def test_admin_can_reset_password_with_email_entered_twice_without_spaces(self, find_user, get_user, set_password):
        admin = {'_id': ObjectId(), 'role': 'admin', 'active': True, 'email': 'admin@lpu.in'}
        find_user.return_value = admin
        get_user.return_value = admin
        response = self.client.post('/forgot-password/', {'stage': 'identify', 'identifier': 'admin@lpu.in'})
        self.assertContains(response, 'Enter your administrator account email in both fields')
        response = self.client.post('/forgot-password/', {'stage': 'admin_verify', 'email': ' Admin @lpu.in ', 'confirm_email': 'admin@lpu.in'})
        self.assertContains(response, 'New password')
        response = self.client.post('/forgot-password/', {'stage': 'password', 'password': 'newpass123', 'confirm_password': 'newpass123'})
        self.assertRedirects(response, '/login/', fetch_redirect_response=False)
        set_password.assert_called_once_with(str(admin['_id']), 'newpass123')

    @patch('accounts.views.get_user_by_id')
    @patch('accounts.views.find_user_by_identifier')
    def test_admin_reset_rejects_mismatched_email_entries(self, find_user, get_user):
        admin = {'_id': ObjectId(), 'role': 'admin', 'active': True, 'email': 'admin@lpu.in'}
        find_user.return_value = admin
        get_user.return_value = admin
        self.client.post('/forgot-password/', {'stage': 'identify', 'identifier': 'admin@lpu.in'})
        response = self.client.post('/forgot-password/', {'stage': 'admin_verify', 'email': 'admin@lpu.in', 'confirm_email': 'other@lpu.in'})
        self.assertContains(response, 'Enter the administrator account email correctly in both fields')
        self.assertNotIn('password_reset_verified', self.client.session)

    @patch('accounts.views.set_user_password')
    @patch('accounts.views.get_user_by_id')
    @patch('accounts.views.find_user_by_identifier')
    def test_blank_answer_can_complete_password_reset(self, find_user, get_user, set_password):
        user = {
            '_id': 'mongo-user-id',
            'active': True,
            'recovery_question': "What is your pet's name?",
            'recovery_answer_hash': make_password(''),
        }
        find_user.return_value = user
        get_user.return_value = user

        response = self.client.get('/')
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Lovely Professional University')
        response = self.client.get('/forgot-password/')
        self.assertEqual(response.status_code, 200)

        response = self.client.post('/forgot-password/', {
            'stage': 'identify', 'identifier': '12345678',
        })
        self.assertContains(response, "What is your pet&#x27;s name?")
        response = self.client.post('/forgot-password/', {
            'stage': 'answer', 'recovery_answer': '',
        })
        self.assertContains(response, 'New password')
        response = self.client.post('/forgot-password/', {
            'stage': 'password', 'password': 'newpass123',
            'confirm_password': 'newpass123',
        })

        self.assertRedirects(response, '/login/', fetch_redirect_response=False)
        set_password.assert_called_once_with('mongo-user-id', 'newpass123')

    @patch('accounts.views.set_user_password')
    @patch('accounts.views.get_user_by_id')
    @patch('accounts.views.find_user_by_identifier')
    def test_staff_can_reset_password_with_exact_recorded_name_and_email(
        self, find_user, get_user, set_password
    ):
        staff = {
            '_id': ObjectId(),
            'role': 'staff',
            'active': True,
            'full_name': 'Staff Member',
            'email': 'staff@lpu.in',
        }
        find_user.return_value = staff
        get_user.return_value = staff

        response = self.client.post('/forgot-password/', {
            'stage': 'identify', 'identifier': 'staff@lpu.in',
        })
        self.assertContains(response, 'Full name exactly as recorded')
        response = self.client.post('/forgot-password/', {
            'stage': 'staff_verify',
            'full_name': 'Staff Member',
            'email': 'staff@lpu.in',
        })
        self.assertContains(response, 'New password')
        response = self.client.post('/forgot-password/', {
            'stage': 'password', 'password': 'newpass123',
            'confirm_password': 'newpass123',
        })

        self.assertRedirects(response, '/login/', fetch_redirect_response=False)
        set_password.assert_called_once_with(str(staff['_id']), 'newpass123')

    @patch('accounts.views.get_user_by_id')
    @patch('accounts.views.find_user_by_identifier')
    def test_staff_reset_rejects_email_with_whitespace(
        self, find_user, get_user
    ):
        staff = {
            '_id': ObjectId(),
            'role': 'staff',
            'active': True,
            'full_name': 'Staff Member',
            'email': 'staff@lpu.in',
        }
        find_user.return_value = staff
        get_user.return_value = staff
        self.client.post('/forgot-password/', {
            'stage': 'identify', 'identifier': 'staff@lpu.in',
        })

        response = self.client.post('/forgot-password/', {
            'stage': 'staff_verify',
            'full_name': 'Staff Member',
            'email': 'staff @lpu.in',
        })

        self.assertContains(response, 'Full name exactly as recorded')
        self.assertNotIn('password_reset_verified', self.client.session)


@override_settings(STORAGES={
	'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'},
	'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'},
})
class ProfileViewTests(TestCase):
	@patch('accounts.views.get_student_profile')
	@patch('accounts.views.get_user_by_id')
	def test_profile_displays_student_uid_and_editable_fields(self, get_user, get_profile):
		get_user.return_value = {
			'_id': 'mongo-user-id', 'role': 'student', 'full_name': 'Student Example',
			'email': 'student@lpu.in',
		}
		get_profile.return_value = {
			'registration_number': '12345678', 'department': 'CSE', 'year': '2',
			'id_card': {
				'public_id': 'lpu_nexus/id_cards/student',
				'resource_type': 'image', 'format': 'png',
				'delivery_type': 'authenticated',
			},
		}
		session = self.client.session
		session['lpu_user_id'] = 'mongo-user-id'
		session['lpu_user_role'] = 'student'
		session.save()

		response = self.client.get('/profile/')

		self.assertEqual(response.status_code, 200)
		self.assertContains(response, '12345678')
		self.assertContains(response, 'Change password')
		self.assertContains(response, 'Delete account')
		self.assertContains(response, '/profile/id-card/')
		self.assertContains(response, 'sidebar-profile-photo')

	@patch('accounts.views.identity_card_download_url', return_value='https://res.cloudinary.com/private-card')
	@patch('accounts.views.get_student_profile')
	def test_student_id_card_redirects_to_temporary_cloudinary_url(
		self, get_profile, cloudinary_url
	):
		get_profile.return_value = {
			'id_card': {
				'public_id': 'lpu_nexus/id_cards/student',
				'resource_type': 'image', 'format': 'png',
				'delivery_type': 'authenticated',
			},
		}
		session = self.client.session
		session['lpu_user_id'] = 'mongo-user-id'
		session['lpu_user_role'] = 'student'
		session.save()

		response = self.client.get('/profile/id-card/')

		self.assertRedirects(
			response, cloudinary_url.return_value, fetch_redirect_response=False,
		)
		cloudinary_url.assert_called_once_with(get_profile.return_value['id_card'])

	@patch('accounts.views.identity_card_download_url')
	@patch('accounts.views.get_student_profile')
	def test_student_cannot_access_another_students_id_card_route(
		self, get_profile, cloudinary_url
	):
		session = self.client.session
		session['lpu_user_id'] = 'mongo-user-id'
		session['lpu_user_role'] = 'student'
		session.save()

		response = self.client.get('/nexus-admin/students/other-user/id-card/')

		self.assertEqual(response.status_code, 403)
		get_profile.assert_not_called()
		cloudinary_url.assert_not_called()

	@patch('accounts.views.set_user_password')
	@patch('accounts.views.verify_current_password', return_value=True)
	@patch('accounts.views.get_user_by_id')
	def test_profile_changes_password_after_current_password_verification(
		self, get_user, verify_password, set_password
	):
		get_user.return_value = {
			'_id': 'mongo-user-id', 'role': 'staff', 'full_name': 'Staff Example',
			'email': 'staff@lpu.in',
		}
		session = self.client.session
		session['lpu_user_id'] = 'mongo-user-id'
		session['lpu_user_role'] = 'staff'
		session.save()

		response = self.client.post('/profile/', {
			'action': 'change_password', 'current_password': 'oldpass',
			'new_password': 'newpass123', 'confirm_password': 'newpass123',
		})

		self.assertRedirects(response, '/profile/', fetch_redirect_response=False)
		verify_password.assert_called_once_with(get_user.return_value, 'oldpass')
		set_password.assert_called_once_with('mongo-user-id', 'newpass123')

	@patch('accounts.views.set_user_password')
	@patch('accounts.views.verify_current_password', return_value=True)
	@patch('accounts.views.get_user_by_id')
	def test_admin_can_change_password_without_account_deletion_controls(
		self, get_user, verify_password, set_password
	):
		get_user.return_value = {
			'_id': 'admin-user-id', 'role': 'admin', 'full_name': 'Admin',
			'email': 'admin@lpu.in',
		}
		session = self.client.session
		session['lpu_user_id'] = 'admin-user-id'
		session['lpu_user_role'] = 'admin'
		session.save()

		response = self.client.get('/profile/')

		self.assertEqual(response.status_code, 200)
		self.assertContains(response, 'Change password')
		self.assertNotContains(response, 'Delete account')
		response = self.client.post('/profile/', {
			'action': 'change_password', 'current_password': 'oldpass',
			'new_password': 'newpass123', 'confirm_password': 'newpass123',
		})

		self.assertRedirects(response, '/profile/', fetch_redirect_response=False)
		verify_password.assert_called_once_with(get_user.return_value, 'oldpass')
		set_password.assert_called_once_with('admin-user-id', 'newpass123')

	@patch('accounts.views.delete_account')
	@patch('accounts.views.get_user_by_id')
	def test_admin_account_cannot_be_deleted_from_profile(self, get_user, delete_account):
		get_user.return_value = {
			'_id': 'admin-user-id', 'role': 'admin', 'full_name': 'Admin',
			'email': 'admin@lpu.in',
		}
		session = self.client.session
		session['lpu_user_id'] = 'admin-user-id'
		session['lpu_user_role'] = 'admin'
		session.save()

		response = self.client.post('/profile/', {
			'action': 'delete_account', 'confirmation': 'DELETE',
		})

		self.assertEqual(response.status_code, 200)
		self.assertContains(response, 'Administrator accounts cannot be deleted')
		delete_account.assert_not_called()

	@patch('accounts.views.create_admin_account')
	def test_admin_can_create_another_admin(self, create_admin):
		create_admin.return_value = ({
			'full_name': 'New Admin', 'email': 'new@lpu.in',
		}, None)
		session = self.client.session
		session['lpu_user_id'] = 'creator-id'
		session['lpu_user_role'] = 'admin'
		session.save()

		response = self.client.post('/nexus-admin/admins/create/', {
			'full_name': 'New Admin', 'email': 'new@lpu.in',
			'password': 'newpass123', 'confirm_password': 'newpass123',
		})

		self.assertRedirects(
			response, '/nexus-admin/admins/', fetch_redirect_response=False,
		)
		create_admin.assert_called_once_with(
			'new@lpu.in', 'newpass123', 'New Admin', 'creator-id',
		)

	@patch('accounts.views.get_current_user')
	@patch('accounts.views.list_admins')
	def test_admin_list_shows_all_admin_records(self, list_admins_mock, current_user):
		list_admins_mock.return_value = [
			{
				'_id': ObjectId(), 'email': 'first@lpu.in',
				'full_name': 'First Admin', 'active': True,
			},
			{
				'_id': ObjectId(), 'email': 'second@lpu.in',
				'full_name': 'Second Admin', 'active': True,
			},
		]
		session = self.client.session
		session['lpu_user_id'] = 'admin-id'
		session['lpu_user_role'] = 'admin'
		session.save()

		response = self.client.get('/nexus-admin/admins/')

		self.assertEqual(response.status_code, 200)
		self.assertContains(response, 'First Admin')
		self.assertContains(response, 'Second Admin')

	@patch('accounts.views.update_account_details', return_value=(True, None))
	@patch('accounts.views.get_user_by_id')
	def test_profile_updates_staff_details(self, get_user, update_details):
		get_user.return_value = {
			'_id': 'mongo-user-id', 'role': 'staff', 'full_name': 'Staff Example',
			'email': 'staff@lpu.in',
		}
		session = self.client.session
		session['lpu_user_id'] = 'mongo-user-id'
		session['lpu_user_role'] = 'staff'
		session.save()

		response = self.client.post('/profile/', {
			'action': 'update_details', 'full_name': 'Updated Staff',
			'email': 'updated@lpu.in', 'department': 'CSE',
			'designation': 'Faculty', 'phone': '1234567890',
		})

		self.assertRedirects(response, '/profile/', fetch_redirect_response=False)
		update_details.assert_called_once_with(
			'mongo-user-id', 'Updated Staff', 'updated@lpu.in', 'CSE', '',
			'Faculty', '1234567890',
		)
		self.assertEqual(self.client.session['lpu_user_name'], 'Updated Staff')

	@patch('accounts.views.delete_account')
	@patch('accounts.views.get_user_by_id')
	@patch('accounts.views.verify_current_password', return_value=True)
	def test_profile_deletes_account_only_after_password_and_confirmation(
		self, verify_password, get_user, delete_account
	):
		get_user.return_value = {
			'_id': 'mongo-user-id', 'role': 'staff', 'full_name': 'Staff Example',
			'email': 'staff@lpu.in',
		}
		delete_account.return_value = get_user.return_value
		session = self.client.session
		session['lpu_user_id'] = 'mongo-user-id'
		session['lpu_user_role'] = 'staff'
		session.save()

		response = self.client.post('/profile/', {
			'action': 'delete_account', 'delete_password': 'current-pass',
			'confirmation': 'DELETE',
		})

		self.assertRedirects(response, '/', fetch_redirect_response=False)
		delete_account.assert_called_once_with('mongo-user-id', 'current-pass')
		self.assertNotIn('lpu_user_id', self.client.session)

	@patch('accounts.views.delete_profile_image')
	@patch('accounts.views.update_profile_image', return_value=True)
	@patch('accounts.views.save_profile_image')
	@patch('accounts.views.get_user_by_id')
	def test_profile_photo_upload_stores_both_urls_and_updates_session(
		self, get_user, save_image, update_image, delete_image
	):
		get_user.return_value = {
			'_id': 'mongo-user-id',
			'role': 'student',
			'profile_image_path': 'profile_images/old.png',
			'profile_image_public_id': 'lpu_nexus/profile_images/old',
		}
		new_image = {
			'path': 'profile_images/new.png',
			'url': 'https://res.cloudinary.com/example/image/upload/new.png',
			'public_id': 'lpu_nexus/profile_images/new',
		}
		save_image.return_value = new_image
		session = self.client.session
		session['lpu_user_id'] = 'mongo-user-id'
		session['lpu_user_role'] = 'student'
		session.save()

		response = self.client.post('/profile/photo/', {
			'profile_image': SimpleUploadedFile('new.png', b'image', content_type='image/png'),
		})

		self.assertRedirects(response, '/profile/', fetch_redirect_response=False)
		update_image.assert_called_once_with('mongo-user-id', new_image)
		delete_image.assert_called_once_with({
			'profile_image_path': 'profile_images/old.png',
			'profile_image_public_id': 'lpu_nexus/profile_images/old',
		})
		self.assertEqual(self.client.session['lpu_user_image'], new_image['url'])


class RegistrationIdVerificationTests(TestCase):
	@patch('accounts.id_card_verification._extract_card_text')
	def test_card_text_must_match_name_and_uid(self, extract_text):
		extract_text.return_value = 'LOVELY PROFESSIONAL UNIVERSITY\nStudent: Asha Rao\nUID: 1234-5678'

		result = verify_student_id_card(None, 'Asha Rao', '12345678')

		self.assertTrue(result['name_matches'])
		self.assertTrue(result['registration_number_matches'])

	@patch('accounts.views.create_student')
	@patch('accounts.views.verify_student_id_card')
	@patch('accounts.views.save_identity_card')
	def test_matching_card_is_saved_and_account_is_created(
		self, save_card, verify_card, create_student
	):
		save_card.return_value = {
			'public_id': 'lpu_nexus/id_cards/student',
			'resource_type': 'image', 'format': 'png',
			'delivery_type': 'authenticated',
		}
		verify_card.return_value = {
			'name_matches': True, 'registration_number_matches': True,
		}
		create_student.return_value = ({
			'_id': 'mongo-user-id', 'role': 'student', 'full_name': 'Student Example',
		}, None)
		response = self.client.post('/register/', {
			'full_name': 'Student Example',
			'registration_number': '12345678',
			'email': 'student@lpu.in',
			'department': 'CSE', 'year': '2',
			'recovery_question': 'pet', 'recovery_answer': 'Milo',
			'password': 'pass1234', 'confirm_password': 'pass1234',
			'id_card': SimpleUploadedFile('id.png', b'image', content_type='image/png'),
		})

		self.assertRedirects(response, '/dashboard/', fetch_redirect_response=False)
		verify_card.assert_called_once()
		create_student.assert_called_once()
		save_card.assert_called_once()
		self.assertEqual(
			create_student.call_args.kwargs['id_card'],
			save_card.return_value,
		)
		self.assertEqual(
			create_student.call_args.kwargs['id_verification_status'],
			'verified',
		)

	@patch('accounts.views.create_student')
	@patch('accounts.views.verify_student_id_card')
	@patch('accounts.views.save_identity_card')
	def test_registration_sends_uncertain_ocr_to_private_manual_review(
		self, save_card, verify_card, create_student
	):
		save_card.return_value = {
			'public_id': 'lpu_nexus/id_cards/student',
			'resource_type': 'image', 'format': 'png',
			'delivery_type': 'authenticated',
		}
		verify_card.return_value = {
			'name_matches': False, 'registration_number_matches': True,
		}
		create_student.return_value = ({
			'_id': 'mongo-user-id', 'role': 'student',
			'full_name': 'Student Example',
			'id_verification_status': 'pending',
		}, None)
		response = self.client.post('/register/', {
			'full_name': 'Student Example',
			'registration_number': '12345678',
			'email': 'student@lpu.in',
			'department': 'CSE',
			'year': '2',
			'recovery_question': 'pet',
			'recovery_answer': 'Milo',
			'password': 'pass1234',
			'confirm_password': 'pass1234',
			'id_card': SimpleUploadedFile('id.png', b'image', content_type='image/png'),
		})

		self.assertRedirects(
			response, '/verification/pending/', fetch_redirect_response=False,
		)
		self.assertEqual(
			create_student.call_args.kwargs['id_verification_status'], 'pending',
		)
		self.assertEqual(
			create_student.call_args.kwargs['id_card'], save_card.return_value,
		)
		self.assertEqual(
			self.client.session['lpu_id_verification_status'], 'pending',
		)

	def test_pending_student_is_blocked_from_application_routes(self):
		session = self.client.session
		session['lpu_user_id'] = 'mongo-user-id'
		session['lpu_user_role'] = 'student'
		session['lpu_id_verification_status'] = 'pending'
		session.save()

		response = self.client.get('/profile/')

		self.assertRedirects(
			response, '/verification/pending/', fetch_redirect_response=False,
		)

	@patch('accounts.views.identity_card_download_url')
	@patch('accounts.views.get_student_profile')
	@patch('accounts.views.get_user_by_id')
	def test_staff_can_view_only_pending_student_id_cards(
		self, get_user, get_profile, download_url,
	):
		pending_user_id = str(ObjectId())
		session = self.client.session
		session['lpu_user_id'] = str(ObjectId())
		session['lpu_user_role'] = 'staff'
		session.save()
		get_user.return_value = {
			'role': 'student', 'id_verification_status': 'pending',
		}
		get_profile.return_value = {
			'id_card': {
				'public_id': 'lpu_nexus/id_cards/pending',
				'resource_type': 'image', 'format': 'png',
				'delivery_type': 'authenticated',
			},
		}
		download_url.return_value = 'https://cloudinary.example/temporary'

		response = self.client.get(
			f'/nexus-admin/students/{pending_user_id}/id-card/',
		)

		self.assertEqual(response.status_code, 302)
		self.assertEqual(response.url, download_url.return_value)

		get_user.return_value = {
			'role': 'student', 'id_verification_status': 'verified',
		}
		response = self.client.get(
			f'/nexus-admin/students/{pending_user_id}/id-card/',
		)
		self.assertEqual(response.status_code, 403)
		self.assertEqual(download_url.call_count, 1)


class IdCardDocumentReadTests(SimpleTestCase):
	def test_ocr_preparation_caps_large_images(self):
		image = Image.new('RGB', (4000, 2000), 'white')

		prepared = _prepare_image(image)

		self.assertEqual(max(prepared.size), MAX_OCR_IMAGE_DIMENSION)

	def test_ocr_timeout_does_not_run_an_unbounded_retry(self):
		image = Image.new('RGB', (1400, 700), 'white')
		pytesseract = Mock()
		pytesseract.image_to_string.side_effect = RuntimeError(
			'Tesseract process timeout',
		)

		text, timed_out = _run_image_ocr(image, pytesseract, '--oem 3 --psm 6')

		self.assertEqual(text, '')
		self.assertTrue(timed_out)
		pytesseract.image_to_string.assert_called_once()
		self.assertEqual(
			pytesseract.image_to_string.call_args.kwargs['timeout'],
			OCR_TIMEOUT_SECONDS,
		)

	def test_ocr_uses_one_bounded_layout_for_each_image(self):
		image = Image.new('RGB', (400, 200), 'white')
		pytesseract = Mock()
		pytesseract.image_to_string.return_value = 'Name: Asha Rao\nUID: 12345678'

		text = _extract_image_text(image, pytesseract)

		pytesseract.image_to_string.assert_called_once()
		self.assertIn('asharao', normalize_id_text(text))
		self.assertTrue(registration_number_matches(text, '12345678'))

	@patch('accounts.id_card_verification._extract_image_text')
	def test_pdf_ocr_scans_the_full_page_with_embedded_images(self, extract_text):
		image_data = BytesIO()
		Image.new('RGB', (16, 16), 'white').save(image_data, format='PNG')
		document = pymupdf.open()
		page = document.new_page(width=600, height=338)
		page.insert_image(
			pymupdf.Rect(10, 10, 26, 26), stream=image_data.getvalue(),
		)
		uploaded_file = SimpleUploadedFile('student-card.pdf', document.tobytes())
		document.close()
		extract_text.side_effect = lambda image, *_args: (
			'Asha Rao UID 12345678' if image.width > 100 else ''
		)

		result = verify_student_id_card(
			uploaded_file, 'Asha Rao', '12345678',
		)

		self.assertTrue(result['name_matches'])
		self.assertTrue(result['registration_number_matches'])
		self.assertGreater(extract_text.call_args.args[0].width, 100)


class NotificationServiceTests(SimpleTestCase):
	@patch('accounts.notification_services.notifications')
	@patch('accounts.notification_services.users')
	def test_role_broadcast_creates_one_inbox_item_per_matching_user(
		self, users, notifications
	):
		student_id = ObjectId()
		staff_id = ObjectId()
		users.return_value.find.return_value = [
			{'_id': student_id, 'role': 'student'},
			{'_id': staff_id, 'role': 'staff'},
		]
		notifications.return_value.insert_many.return_value.inserted_ids = [
			ObjectId(), ObjectId(),
		]

		from .notification_services import notify_roles
		count = notify_roles(
			['student', 'staff'], 'Campus update', 'The library is open.',
			{'id': str(ObjectId()), 'full_name': 'Admin', 'role': 'admin'},
		)

		self.assertEqual(count, 2)
		query = users.return_value.find.call_args.args[0]
		self.assertEqual(query['role'], {'$in': ['student', 'staff']})
		documents = notifications.return_value.insert_many.call_args.args[0]
		self.assertEqual([item['user_id'] for item in documents], [student_id, staff_id])
		self.assertTrue(all(item['read'] is False for item in documents))

	@patch('accounts.notification_services.notifications')
	def test_mark_read_is_scoped_to_notification_owner(self, notifications):
		from .notification_services import mark_notification_read
		notification_id = ObjectId()
		user_id = ObjectId()
		notifications.return_value.update_one.return_value.matched_count = 1

		updated = mark_notification_read(str(notification_id), str(user_id))

		self.assertTrue(updated)
		query = notifications.return_value.update_one.call_args.args[0]
		self.assertEqual(query, {'_id': notification_id, 'user_id': user_id})


class StudentCalculatorTests(SimpleTestCase):
    def test_attendance_plan_observes_exact_75_percent_boundary(self):
        result = calculate_attendance(20, 15, 4)

        self.assertEqual(result['attendance_percent'], Decimal('75.00'))
        self.assertTrue(result['can_reach_target'])
        self.assertEqual(result['max_classes_to_miss'], 1)
        self.assertEqual(result['classes_to_attend'], 3)

    def test_attendance_plan_reports_when_target_is_no_longer_reachable(self):
        result = calculate_attendance(10, 6, 4)

        self.assertFalse(result['can_reach_target'])
        self.assertIsNone(result['max_classes_to_miss'])
        self.assertEqual(result['classes_to_attend'], 4)
        self.assertEqual(result['classes_needed_to_recover'], 6)
        self.assertEqual(
            result['projected_percent_if_attend_all'], Decimal('71.43'),
        )

    def test_attendance_rejects_counts_outside_valid_range(self):
        with self.assertRaises(CalculatorInputError):
            calculate_attendance(5, 6, 3)
        with self.assertRaises(CalculatorInputError):
            calculate_attendance(5, 3, -1)

    def test_gpa_uses_credit_weighted_points_and_maps_marks_to_grades(self):
        result = calculate_gpa(
            ['Algorithms', 'Networks'],
            ['3', '1'],
            ['90', '80'],
            ['graded', 'graded'],
        )

        self.assertEqual(result['gpa'], Decimal('8.750'))
        self.assertEqual(result['graded_credits'], Decimal('4.000'))
        self.assertEqual(result['courses'][0]['grade'], 'A+ (Excellent)')
        self.assertEqual(result['courses'][1]['grade'], 'A (Very Good)')

    def test_grade_scale_boundaries_match_marks_out_of_100(self):
        result = calculate_gpa(
            [
                'Perfect', 'Excellent', 'Very good', 'Good', 'Above average',
                'Average', 'Pass', 'Fail',
            ],
            ['1'] * 8,
            ['100', '90', '80', '70', '60', '50', '40', '39.99'],
            ['graded'] * 8,
        )

        self.assertEqual(
            [course['grade'] for course in result['courses']],
            [
                '10.000 Grade Points',
                'A+ (Excellent)',
                'A (Very Good)',
                'B+ (Good)',
                'B (Above Average)',
                'C (Average)',
                'D (Pass)',
                'F (Fail)',
            ],
        )

    def test_cumulative_gpa_combines_previous_graded_credits(self):
        result = calculate_gpa(
            ['Current course'],
            ['3'],
            ['90'],
            ['graded'],
            cumulative=True,
            previous_gpa='8',
            previous_credits='30',
        )

        self.assertEqual(result['gpa'], Decimal('8.091'))
        self.assertEqual(result['graded_credits'], Decimal('33.000'))

    def test_satisfactory_courses_are_excluded_from_gpa_and_credits(self):
        result = calculate_gpa(
            ['Credit course', 'Qualifying course'],
            ['3', ''],
            ['80', ''],
            ['graded', 'satisfactory'],
        )

        self.assertEqual(result['gpa'], Decimal('8.000'))
        self.assertEqual(result['graded_credits'], Decimal('3.000'))
        self.assertEqual(result['courses'][1]['grade'], 'S (Satisfactory)')

    def test_gpa_rejects_invalid_marks_and_unweighted_only_courses(self):
        with self.assertRaises(CalculatorInputError):
            calculate_gpa(['Course'], ['3'], ['101'], ['graded'])
        with self.assertRaises(CalculatorInputError):
            calculate_gpa(['Qualifying course'], [''], [''], ['satisfactory'])


class StudentCalculatorViewTests(TestCase):
    def setUp(self):
        session = self.client.session
        session['lpu_user_id'] = 'student-id'
        session['lpu_user_role'] = 'student'
        session.save()

    def test_student_can_open_calculators(self):
        response = self.client.get('/student/calculators/')

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '75% attendance planner')
        self.assertContains(response, 'Credit-weighted TGPA &amp; CGPA')

    def test_non_student_cannot_open_calculators(self):
        session = self.client.session
        session['lpu_user_role'] = 'staff'
        session.save()

        response = self.client.get('/student/calculators/')

        self.assertRedirects(
            response, '/dashboard/', fetch_redirect_response=False,
        )

    def test_attendance_form_renders_calculation_result(self):
        response = self.client.post('/student/calculators/', {
            'calculator_type': 'attendance',
            'total_classes': '20',
            'classes_attended': '15',
            'classes_remaining': '4',
        })

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.context['attendance_result']['max_classes_to_miss'], 1,
        )

    def test_gpa_form_renders_calculation_result(self):
        response = self.client.post('/student/calculators/', {
            'calculator_type': 'gpa',
            'gpa_mode': 'tgpa',
            'course_name': ['Algorithms'],
            'course_credits': ['3'],
            'course_marks': ['90'],
            'course_type': ['graded'],
        })

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '9.000')
        self.assertContains(response, 'A+ (Excellent)')


class StaleStudentDashboardSessionTests(TestCase):
	def setUp(self):
		session = self.client.session
		session['lpu_user_id'] = 'deleted-user-id'
		session['lpu_user_role'] = 'student'
		session.save()

	@patch('accounts.views.get_current_user', return_value=None)
	def test_missing_user_clears_session_and_redirects_to_login(self, _get_user):
		response = self.client.get('/dashboard/student/')

		self.assertRedirects(
			response, '/login/', fetch_redirect_response=False,
		)
		self.assertNotIn('lpu_user_id', self.client.session)


class LoginRecaptchaTests(TestCase):
	@override_settings(
		DEBUG=False,
		RECAPTCHA_SITE_KEY='site-key',
		RECAPTCHA_SECRET_KEY='secret-key',
	)
	@patch('accounts.views.verify_google_recaptcha', return_value=False)
	@patch('accounts.views.authenticate_user')
	def test_login_rejects_unverified_recaptcha(self, authenticate, _verify):
		response = self.client.post('/login/', {
			'identifier': 'student@lpu.in',
			'password': 'password',
			'g-recaptcha-response': 'invalid-token',
		})

		self.assertEqual(response.status_code, 200)
		authenticate.assert_not_called()
