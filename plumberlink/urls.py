from django.contrib import admin
from django.urls import path, re_path
from django.views.static import serve
from django.conf import settings
from django.shortcuts import redirect
from django.urls import reverse

from core import admin_api, api, app_views, payment_api, views as v
from core import payments as payment_core


def legacy_plumbers(request):
    """Old /plumbers/ links (and any printed QRs) -> universal listing, plumber tab."""
    qs = request.GET.copy()
    qs["category"] = "plumber"
    return redirect(f"{reverse('professional_list')}?{qs.urlencode()}")


def legacy_plumber_detail(request, pk):
    return redirect("professional_detail", pk=pk)


urlpatterns = [
    path("django-admin/", admin.site.urls),
    # Customer site
    path("", v.home, name="home"),
    path("professionals/", v.provider_list, name="professional_list"),
    path("professionals/<int:pk>/", v.provider_detail, name="professional_detail"),
    path("plumbers/", legacy_plumbers),            # backward compat
    path("plumbers/<int:pk>/", legacy_plumber_detail),  # backward compat
    path("book/<int:provider_id>/", v.booking_create, name="booking_create"),
    path("booking/<str:ref>/", v.booking_detail, name="booking_detail"),
    path("track/", v.booking_track, name="booking_track"),
    path("review/<str:token>/", v.review_create, name="review_create"),
    path("q/<slug:slug>/", v.qr_redirect, name="qr_redirect"),
    # Customer accounts
    path("account/register/", v.customer_register, name="customer_register"),
    path("account/login/", v.customer_login, name="customer_login"),
    path("account/logout/", v.customer_logout, name="customer_logout"),
    path("account/", v.customer_dashboard, name="customer_dashboard"),
    path("account/profile/", v.customer_profile, name="customer_profile"),
    # Provider area
    path("provider/register/", v.provider_register, name="provider_register"),
    path("provider/login/", v.provider_login, name="provider_login"),
    path("provider/logout/", v.provider_logout, name="provider_logout"),
    path("provider/pending/", v.provider_pending, name="provider_pending"),
    path("provider/", v.provider_dashboard, name="provider_dashboard"),
    path("provider/bookings/", v.provider_bookings, name="provider_bookings"),
    path("provider/profile/", v.provider_profile, name="provider_profile"),
    path("provider/reviews/", v.provider_reviews, name="provider_reviews"),
    path("provider/earnings/", v.provider_earnings, name="provider_earnings"),
    # Admin panel
    path("admin-panel/", v.admin_dashboard, name="admin_dashboard"),
    path("admin-panel/providers/", v.admin_providers, name="admin_providers"),
    path("admin-panel/customers/", v.admin_customers, name="admin_customers"),
    path("admin-panel/categories/", v.admin_categories, name="admin_categories"),
    path("admin-panel/categories/new/", v.admin_category_edit, name="admin_category_new"),
    path("admin-panel/categories/<int:pk>/", v.admin_category_edit, name="admin_category_edit"),
    path("admin-panel/categories/<int:pk>/delete/", v.admin_category_delete, name="admin_category_delete"),
    path("admin-panel/bookings/", v.admin_bookings, name="admin_bookings"),
    path("admin-panel/finance/", v.admin_finance_page, name="admin_finance_page"),
    path("admin-panel/reviews/", v.admin_reviews, name="admin_reviews"),
    path("admin-panel/qr/", v.admin_qr_list, name="admin_qr_list"),
    path("admin-panel/qr/new/", v.admin_qr_create, name="admin_qr_create"),
    path("admin-panel/qr/<slug:slug>/", v.admin_qr_detail, name="admin_qr_detail"),
    path("admin-panel/settings/", v.admin_settings, name="admin_settings"),
    # The two apps (PWA shells over API v1); admin website is /admin-panel/
    path("app/", app_views.customer_app, name="customer_app"),
    path("app/sw.js", app_views.customer_sw, name="customer_sw"),
    path("pro-app/", app_views.pro_app, name="pro_app"),
    path("pro-app/sw.js", app_views.pro_sw, name="pro_sw"),
    # API v1 — one backend for customer app, pro app and admin website
    path("api/v1/health/", api.health, name="api_health"),
    path("api/v1/categories/", api.categories, name="api_categories"),
    path("api/v1/localities/", api.localities, name="api_localities"),
    path("api/v1/providers/", api.providers, name="api_providers"),
    path("api/v1/providers/<int:pk>/", api.provider_detail, name="api_provider_detail"),
    path("api/v1/bookings/", api.booking_create, name="api_booking_create"),
    path("api/v1/bookings/<str:ref>/", api.booking_track, name="api_booking_track"),
    path("api/v1/customer/register/", api.customer_register, name="api_customer_register"),
    path("api/v1/customer/login/", api.customer_login, name="api_customer_login"),
    path("api/v1/customer/otp-login/", api.customer_otp_login, name="api_customer_otp_login"),
    path("api/v1/customer/otp/send/", api.customer_otp_send, name="api_customer_otp_send"),
    path("api/v1/customer/otp/verify/", api.customer_otp_verify, name="api_customer_otp_verify"),
    path("api/v1/customer/direct-login/", api.customer_direct_login, name="api_customer_direct_login"),
    path("api/v1/customer/logout/", api.customer_logout, name="api_customer_logout"),
    path("api/v1/customer/me/", api.customer_me, name="api_customer_me"),
    path("api/v1/customer/bookings/", api.customer_bookings, name="api_customer_bookings"),
    path("api/v1/customer/bookings/<str:ref>/pay/", api.customer_pay_booking, name="api_customer_pay"),
    path("api/v1/customer/bookings/<str:ref>/rate/", api.customer_rate_booking, name="api_customer_rate"),
    path("api/v1/provider/wallet/", api.provider_wallet, name="api_provider_wallet"),
    path("api/v1/deals/", api.deals, name="api_deals"),
    path("api/v1/provider/earnings/", payment_api.provider_earnings_detail, name="api_provider_earnings"),
    path("api/v1/provider/pay-dues/", payment_api.provider_pay_dues, name="api_pay_dues"),
    path("api/v1/provider/payout/", payment_api.provider_payout_request, name="api_payout"),
    # Free UPI: QR + UTR submission, finance/gateway verification only
    path("api/v1/bookings/<str:ref>/submit-utr/", payment_api.booking_submit_utr, name="booking_submit_utr"),
    path("api/v1/provider/pay-dues/submit-utr/", payment_api.provider_dues_submit_utr, name="dues_submit_utr"),
    path("api/v1/admin/payments/<str:order_id>/verify-utr/", payment_api.admin_verify_utr, name="admin_verify_utr"),
    path("api/v1/payments/webhook/", payment_core.payment_webhook, name="payment_webhook"),
    path("api/v1/customer/bookings/<str:ref>/cashfree/order/", payment_api.customer_cashfree_order, name="cashfree_order"),
    path("api/v1/customer/bookings/<str:ref>/cashfree/verify/", payment_api.customer_cashfree_verify, name="cashfree_verify"),
    path("api/v1/payments/cashfree/webhook/", payment_api.cashfree_webhook, name="cashfree_webhook"),
    path("api/v1/provider/cashfree/vendor/", payment_api.provider_cashfree_vendor, name="cashfree_vendor"),
    path("api/v1/admin/finance/", payment_api.admin_finance, name="admin_finance"),
    path("api/v1/admin/finance/csv/", payment_api.admin_finance_csv, name="admin_finance_csv"),
    path("api/v1/admin/payout/<int:pk>/", payment_api.admin_payout_decide, name="admin_payout_decide"),
    path("api/v1/admin/refund/<str:ref>/", payment_api.admin_refund, name="admin_refund"),
    path("api/v1/admin/correction/", payment_api.admin_correction, name="admin_correction"),
    path("api/v1/provider/bookings/<str:ref>/request-payment/", api.provider_request_payment, name="api_provider_request_payment"),
    path("api/v1/provider/bookings/<str:ref>/confirm-payment/", api.provider_confirm_payment, name="api_provider_confirm_payment"),
    path("api/v1/provider/register/", api.provider_register, name="api_provider_register"),
    path("api/v1/provider/verify-phone/", api.provider_verify_phone, name="api_provider_verify_phone"),
    path("api/v1/provider/verify-email/msg91/", api.provider_verify_email_msg91, name="api_provider_verify_email_msg91"),
    path("api/v1/provider/verify-email/send/", api.provider_verify_email_send, name="api_provider_verify_email_send"),
    path("api/v1/provider/verify-email/confirm/", api.provider_verify_email_confirm, name="api_provider_verify_email_confirm"),
    path("api/v1/provider/login-photo/", api.provider_login_photo, name="api_provider_login_photo"),
    path("api/v1/provider/digilocker/start/", api.digilocker_start, name="api_digilocker_start"),
    path("api/v1/provider/digilocker/status/", api.digilocker_status, name="api_digilocker_status"),
    path("api/v1/provider/digilocker/complete/", api.digilocker_complete, name="api_digilocker_complete"),
    path("api/v1/provider/login/", api.provider_login, name="api_provider_login"),
    path("api/v1/provider/check-phone/", api.provider_check_phone, name="api_provider_check_phone"),
    path("api/v1/provider/logout/", api.provider_logout, name="api_provider_logout"),
    path("api/v1/provider/me/", api.provider_me, name="api_provider_me"),
    path("api/v1/provider/location/", api.provider_location, name="api_provider_location"),
    path("api/v1/provider/availability/", api.provider_availability, name="api_provider_availability"),
    path("api/v1/provider/bookings/", api.provider_bookings, name="api_provider_bookings"),
    path("api/v1/provider/bookings/<str:ref>/status/",
         api.provider_booking_status, name="api_provider_booking_status"),
    path("api/v1/customer/notifications/", api.customer_notifications, name="api_customer_notifications"),
    path("api/v1/customer/notifications/read/", api.customer_notifications_read, name="api_customer_notifications_read"),
    path("api/v1/provider/notifications/", api.provider_notifications, name="api_provider_notifications"),
    path("api/v1/provider/notifications/read/", api.provider_notifications_read, name="api_provider_notifications_read"),
    path("api/v1/otp/msg91-login/", api.msg91_otp_login, name="api_msg91_otp_login"),
    path("api/v1/kyc/verify-documents/", api.kyc_verify_documents, name="api_kyc_verify_documents"),
    path("api/v1/provider/kyc/submit/", api.provider_kyc_submit, name="api_provider_kyc_submit"),
    path("api/v1/provider/kyc/status/", api.provider_kyc_status, name="api_provider_kyc_status"),
    path("api/v1/admin/stats/", api.admin_stats, name="api_admin_stats"),
    # Separate admin website (nammaworkadmin.liveblog365.com)
    path("api/v1/admin/login/", admin_api.admin_login, name="api_admin_login"),
    path("api/v1/admin/me/", admin_api.admin_me, name="api_admin_me"),
    path("api/v1/admin/dashboard/", admin_api.admin_dashboard, name="api_admin_dashboard"),
    path("api/v1/admin/workers/", admin_api.admin_workers, name="api_admin_workers"),
    path("api/v1/admin/workers/<int:pk>/action/", admin_api.admin_worker_action, name="api_admin_worker_action"),
    path("api/v1/admin/bookings/", admin_api.admin_bookings, name="api_admin_bookings"),
    path("api/v1/admin/customers/", admin_api.admin_customers, name="api_admin_customers"),
    path("api/v1/admin/support/", admin_api.admin_support, name="api_admin_support"),
    path("api/v1/admin/support/<int:pk>/action/", admin_api.admin_support_action, name="api_admin_support_action"),
    path("api/v1/admin/settings/", admin_api.admin_settings, name="api_admin_settings"),
    path("api/v1/admin/categories/<int:pk>/toggle/", admin_api.admin_category_toggle, name="api_admin_category_toggle"),
    # Admin v2: roles, 2FA, audit, complaints, catalog, reports, notify
    path("api/v1/admin/2fa/status/", admin_api.admin_2fa_status, name="api_admin_2fa_status"),
    path("api/v1/admin/2fa/setup/", admin_api.admin_2fa_setup, name="api_admin_2fa_setup"),
    path("api/v1/admin/2fa/confirm/", admin_api.admin_2fa_confirm, name="api_admin_2fa_confirm"),
    path("api/v1/admin/2fa/disable/", admin_api.admin_2fa_disable, name="api_admin_2fa_disable"),
    path("api/v1/admin/bookings/<str:ref>/action/", admin_api.admin_booking_action, name="api_admin_booking_action"),
    path("api/v1/admin/customers/<int:pk>/", admin_api.admin_customer_detail, name="api_admin_customer_detail"),
    path("api/v1/admin/customers/<int:pk>/action/", admin_api.admin_customer_action, name="api_admin_customer_action"),
    path("api/v1/admin/catalog/", admin_api.admin_catalog, name="api_admin_catalog"),
    path("api/v1/admin/categories/", admin_api.admin_category_save, name="api_admin_category_create"),
    path("api/v1/admin/categories/<int:pk>/", admin_api.admin_category_save, name="api_admin_category_edit"),
    path("api/v1/admin/services/", admin_api.admin_service_save, name="api_admin_service_create"),
    path("api/v1/admin/services/<int:pk>/", admin_api.admin_service_save, name="api_admin_service_edit"),
    path("api/v1/admin/localities/", admin_api.admin_locality_save, name="api_admin_locality_create"),
    path("api/v1/admin/localities/<int:pk>/", admin_api.admin_locality_save, name="api_admin_locality_edit"),
    path("api/v1/admin/complaints/", admin_api.admin_complaints, name="api_admin_complaints"),
    path("api/v1/admin/complaints/<int:pk>/action/", admin_api.admin_complaint_action, name="api_admin_complaint_action"),
    path("api/v1/admin/reviews/", admin_api.admin_reviews, name="api_admin_reviews"),
    path("api/v1/admin/reviews/<int:pk>/delete/", admin_api.admin_review_delete, name="api_admin_review_delete"),
    path("api/v1/admin/notify/", admin_api.admin_notify_send, name="api_admin_notify_send"),
    path("api/v1/admin/notify/log/", admin_api.admin_notify_log, name="api_admin_notify_log"),
    path("api/v1/admin/reports/", admin_api.admin_reports, name="api_admin_reports"),
    path("api/v1/admin/reports/csv/", admin_api.admin_reports_csv, name="api_admin_reports_csv"),
    path("api/v1/admin/team/", admin_api.admin_team, name="api_admin_team"),
    path("api/v1/admin/team/create/", admin_api.admin_team_create, name="api_admin_team_create"),
    path("api/v1/admin/team/<int:pk>/action/", admin_api.admin_team_action, name="api_admin_team_action"),
    path("api/v1/admin/audit/", admin_api.admin_audit_log, name="api_admin_audit"),
    path("api/v1/ai-call/", api.ai_call_create, name="api_ai_call"),
    path("api/v1/admin/ai-calls/", api.admin_ai_calls, name="api_admin_ai_calls"),
    path("admin-panel/ai-calls/", v.admin_ai_calls, name="admin_ai_calls"),
    # Pilot media serving (images only; use object storage/CDN at real scale)
    re_path(r"^media/(?P<path>.*\.(png|jpg|jpeg|webp|gif))$", v.media_serve, name="media_serve"),
]
