"""
NammaWork data model — a multi-service local marketplace for Bengaluru.

Roles are derived from the linked records, not a role column:
  - staff / superuser  -> platform admin (Django admin + /admin-panel/)
  - has ProviderProfile -> service professional (any category: plumber,
    electrician, carpenter, ...)
  - has CustomerProfile -> registered customer (booking history, rebook, reviews)
  - everyone else      -> guest (books with name + phone; no account needed)
"""
import secrets

from django.contrib.auth.models import User
from django.db import models
from django.utils.text import slugify


def _ref_code(prefix: str = "NMW") -> str:
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no confusing chars
    return f"{prefix}-{''.join(secrets.choice(alphabet) for _ in range(6))}"


def _default_ref_code() -> str:
    return _ref_code()


def _default_review_token() -> str:
    return secrets.token_urlsafe(16)[:32]


class Locality(models.Model):
    """A named service area inside Bengaluru (later: other cities)."""

    name = models.CharField(max_length=100, unique=True)
    slug = models.SlugField(max_length=100, unique=True, blank=True)
    city = models.CharField(max_length=100, default="Bengaluru")
    active = models.BooleanField(default=True)

    class Meta:
        ordering = ["name"]
        verbose_name_plural = "localities"

    def save(self, *args, **kwargs):
        if not self.slug:
            self.slug = slugify(self.name)
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.name}"


class ServiceCategory(models.Model):
    """Top-level trade: Plumber, Electrician, Carpenter, ... Admin can add more
    any time — listings, profiles, booking and search all key off this table."""

    name = models.CharField(max_length=100, unique=True)
    slug = models.SlugField(max_length=100, unique=True, blank=True)
    icon = models.CharField(max_length=8, default="🔧", help_text="Emoji shown on the category card")
    tagline = models.CharField(max_length=200, blank=True)
    description = models.CharField(max_length=255, blank=True,
                                   help_text="One-line description for the homepage card")
    active = models.BooleanField(default=True)
    sort_order = models.IntegerField(default=0)

    class Meta:
        ordering = ["sort_order", "name"]

    def save(self, *args, **kwargs):
        if not self.slug:
            self.slug = slugify(self.name)
        super().save(*args, **kwargs)

    def __str__(self):
        return self.name


class Service(models.Model):
    """A bookable job type inside a category, e.g. 'Tap / faucet repair'."""

    category = models.ForeignKey(ServiceCategory, on_delete=models.CASCADE, related_name="services")
    name = models.CharField(max_length=120)
    slug = models.SlugField(max_length=120, blank=True)
    short_description = models.CharField(max_length=255, blank=True)
    # Service (labour) charge only, Urban Company Bangalore starting price.
    # New installation items/materials are provided by the customer.
    base_price = models.DecimalField(max_digits=8, decimal_places=2, null=True, blank=True)
    # Deal/problem-card fields (from Claude Step-3 review, 2026-12-25)
    photo = models.FileField(upload_to="services/", blank=True)
    is_deal = models.BooleanField(default=False)
    badge = models.CharField(max_length=30, blank=True)
    old_price = models.DecimalField(max_digits=8, decimal_places=2, null=True, blank=True,
                                    help_text="Only a price really charged before")
    duration = models.CharField(max_length=30, blank=True)
    included = models.TextField(blank=True, help_text="One point per line")
    excluded = models.TextField(blank=True, help_text="One point per line")
    active = models.BooleanField(default=True)
    sort_order = models.IntegerField(default=0)

    class Meta:
        ordering = ["sort_order", "name"]
        unique_together = ("category", "slug")

    def save(self, *args, **kwargs):
        if not self.slug:
            self.slug = slugify(self.name)
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.name} ({self.category.name})"


class ProviderProfile(models.Model):
    """A professional's public profile (any trade). Only listed when approved AND available.

    Categories are derived from the services the professional offers —
    no separate category list to keep in sync.
    """

    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name="provider_profile")
    display_name = models.CharField(max_length=120, help_text="Name shown to customers")
    business_name = models.CharField(max_length=120, blank=True,
                                     help_text="Optional business / shop name")
    phone = models.CharField(max_length=20, help_text="Customer-facing phone number")
    photo = models.ImageField(upload_to="providers/", blank=True, null=True)
    bio = models.TextField(blank=True)
    experience_years = models.PositiveSmallIntegerField(default=0)
    emergency_available = models.BooleanField(default=False)

    services = models.ManyToManyField(Service, through="ProviderService", related_name="providers")
    areas = models.ManyToManyField(Locality, related_name="providers", help_text="Localities served")

    work_start = models.TimeField(default="09:00")
    work_end = models.TimeField(default="19:00")
    work_days = models.CharField(
        max_length=60, default="Mon,Tue,Wed,Thu,Fri,Sat",
        help_text="Comma-separated, e.g. Mon,Tue,Wed,Thu,Fri,Sat",
    )

    # Aadhaar verification via DigiLocker. NEVER store the full Aadhaar
    # number — only last 4 digits + verification status/reference.
    aadhaar_last4 = models.CharField(max_length=4, blank=True,
                                     help_text="Last 4 digits only, for matching")
    aadhaar_verified = models.BooleanField(
        default=False, help_text="True only after DigiLocker (or admin manual) verification")
    aadhaar_verification_method = models.CharField(
        max_length=20, blank=True,
        choices=[("digilocker", "DigiLocker"), ("manual", "Admin manual check")])
    aadhaar_verified_at = models.DateTimeField(null=True, blank=True)
    # Urban Company-style joining details
    profile_photo = models.ImageField(upload_to="workers/", blank=True, null=True)
    work_photo_1 = models.ImageField(upload_to="work/", blank=True, null=True,
        help_text="Past work photo e.g. switch board, CCTV, plumbing work")
    work_photo_2 = models.ImageField(upload_to="work/", blank=True, null=True)
    work_photo_3 = models.ImageField(upload_to="work/", blank=True, null=True)
    pan_last4 = models.CharField(max_length=4, blank=True)
    pan_verified = models.BooleanField(default=False)
    pan_verified_at = models.DateTimeField(null=True, blank=True)
    pan_reference = models.CharField(max_length=120, blank=True)
    pan_rejection_reason = models.CharField(max_length=255, blank=True)
    bank_verified = models.BooleanField(default=False)
    bank_verified_at = models.DateTimeField(null=True, blank=True)
    bank_reference = models.CharField(max_length=120, blank=True)
    bank_rejection_reason = models.CharField(max_length=255, blank=True)
    aadhaar_rejection_reason = models.CharField(max_length=255, blank=True)
    bank_ifsc = models.CharField(max_length=11, blank=True)
    bank_holder_name = models.CharField(max_length=120, blank=True)
    upi_id = models.CharField(max_length=80, blank=True, help_text="For payouts")
    bank_account_last4 = models.CharField(max_length=4, blank=True)
    # Cashfree Easy Split vendor. Full bank account / PAN are NEVER stored:
    # only last4 above + vendor id/status here.
    cashfree_vendor_id = models.CharField(max_length=80, blank=True, db_index=True)
    cashfree_vendor_status = models.CharField(
        max_length=20, default="not_created",
        choices=[("not_created", "Not created"), ("pending", "Pending activation"),
                 ("active", "Active"), ("failed", "Failed")])
    cashfree_vendor_created_at = models.DateTimeField(null=True, blank=True)
    cashfree_vendor_error = models.CharField(max_length=255, blank=True)
    # RazorpayX payout contact/fund account. Full bank number NEVER stored.
    razorpay_contact_id = models.CharField(max_length=60, blank=True)
    razorpay_fund_account_id = models.CharField(max_length=60, blank=True)
    razorpay_fund_instrument = models.CharField(max_length=120, blank=True)
    address = models.CharField(max_length=255, blank=True)
    emergency_contact_name = models.CharField(max_length=120, blank=True)
    emergency_contact_phone = models.CharField(max_length=15, blank=True)
    date_of_birth = models.DateField(null=True, blank=True)
    aadhaar_photo = models.ImageField(
        upload_to="aadhaar/", blank=True, null=True,
        help_text="Aadhaar card photo for admin verification ONLY - never shown publicly")
    digilocker_reference = models.CharField(
        max_length=120, blank=True, help_text="DigiLocker transaction reference, if any")

    # Phone ownership verification (OTP). A worker must prove the number is
    # theirs before approval, so nobody registers with someone else's number.
    phone_verified = models.BooleanField(
        default=False, help_text="True only after OTP (or admin call) verification")
    phone_verified_at = models.DateTimeField(null=True, blank=True)
    # Email ownership verification (OTP code sent by email). email is
    # unique (NULL when absent) so one email = one worker account.
    email = models.EmailField(null=True, blank=True, unique=True)
    email_verified = models.BooleanField(
        default=False, help_text="True only after email OTP verification")
    email_verified_at = models.DateTimeField(null=True, blank=True)

    # Live location while worker is on the app/website, for nearest-worker
    # matching. Customers only ever see distance, never exact coordinates.
    latitude = models.FloatField(null=True, blank=True)
    longitude = models.FloatField(null=True, blank=True)
    location_updated_at = models.DateTimeField(null=True, blank=True)

    is_available = models.BooleanField(default=True, help_text="Master on/off switch for new bookings")
    is_approved = models.BooleanField(default=False, help_text="Admin approval — unapproved profiles are hidden")
    rejection_reason = models.CharField(max_length=255, blank=True,
                                        help_text="Why admin rejected/hid this worker")
    is_suspended = models.BooleanField(default=False,
                                       help_text="Suspended by admin — hidden, cannot go online or accept jobs")
    suspension_reason = models.CharField(max_length=255, blank=True)
    is_featured = models.BooleanField(default=False, help_text="Pinned to the top of listings")
    is_demo = models.BooleanField(default=False, help_text="Sample data — clearly badged in the UI")

    rating_avg = models.FloatField(default=0.0)
    rating_count = models.PositiveIntegerField(default=0)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-is_featured", "-rating_avg", "display_name"]
        verbose_name = "professional"
        verbose_name_plural = "professionals"
        indexes = [
            # Customer search hot path: only approved + available, best first.
            models.Index(fields=["is_approved", "is_available", "-rating_avg"],
                         name="provider_search_idx"),
        ]
        constraints = [
            # One mobile number = one worker account, enforced by the DB
            # (not only app checks) so races cannot create duplicates.
            models.UniqueConstraint(fields=["phone"],
                                    name="provider_phone_unique"),
        ]

    def __str__(self):
        return self.display_name

    @property
    def is_listed(self) -> bool:
        return self.is_approved and self.is_available and not self.is_suspended

    @property
    def categories(self):
        """ServiceCategories this professional offers, derived from their services."""
        cat_ids = (self.offered_services
                       .values_list("service__category_id", flat=True).distinct())
        return ServiceCategory.objects.filter(pk__in=cat_ids).order_by("sort_order", "name")

    @property
    def primary_category(self):
        """First category (by sort order) — used for the listing icon."""
        return self.categories.first()

    def refresh_rating(self):
        from django.db.models import Avg, Count

        agg = self.reviews.aggregate(avg=Avg("rating"), n=Count("id"))
        self.rating_avg = round(agg["avg"] or 0.0, 1)
        self.rating_count = agg["n"] or 0
        self.save(update_fields=["rating_avg", "rating_count"])


class ProviderService(models.Model):
    """One service a provider offers, with optional 'starting at' pricing."""

    provider = models.ForeignKey(ProviderProfile, on_delete=models.CASCADE, related_name="offered_services")
    service = models.ForeignKey(Service, on_delete=models.CASCADE)
    price_from = models.DecimalField(max_digits=8, decimal_places=2, null=True, blank=True,
                                     help_text="Starting price in INR (optional)")
    price_note = models.CharField(max_length=120, blank=True,
                                  help_text="e.g. 'visiting charge adjusted in bill'")

    class Meta:
        unique_together = ("provider", "service")

    def __str__(self):
        return f"{self.provider} — {self.service}"


class Booking(models.Model):
    STATUS_REQUESTED = "requested"
    STATUS_ACCEPTED = "accepted"
    STATUS_ON_THE_WAY = "on_the_way"  # legacy, no longer used in apps
    STATUS_REACHED = "reached"
    STATUS_IN_PROGRESS = "in_progress"
    STATUS_REJECTED = "rejected"
    STATUS_COMPLETED = "completed"
    STATUS_CANCELLED = "cancelled"
    STATUS_CHOICES = [
        (STATUS_REQUESTED, "Requested"),
        (STATUS_ACCEPTED, "Accepted"),
        (STATUS_ON_THE_WAY, "On the way"),
        (STATUS_REACHED, "Reached location"),
        (STATUS_IN_PROGRESS, "Service started"),
        (STATUS_REJECTED, "Rejected"),
        (STATUS_COMPLETED, "Completed"),
        (STATUS_CANCELLED, "Cancelled"),
    ]
    # Linear happy-path shown to customers as a timeline.
    STATUS_FLOW = [STATUS_REQUESTED, STATUS_ACCEPTED, STATUS_REACHED,
                   STATUS_IN_PROGRESS, STATUS_COMPLETED]

    ref_code = models.CharField(max_length=16, unique=True, default=_default_ref_code)
    # Client-generated key: a retried/double-tapped booking POST returns
    # the same booking instead of creating a duplicate (idempotency).
    idempotency_key = models.CharField(max_length=64, unique=True, null=True, blank=True)
    provider = models.ForeignKey(ProviderProfile, on_delete=models.CASCADE, related_name="bookings")
    customer = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                                 related_name="customer_bookings",
                                 help_text="Linked when the customer books from their account")
    customer_name = models.CharField(max_length=120)
    customer_phone = models.CharField(max_length=20)
    service = models.ForeignKey(Service, on_delete=models.SET_NULL, null=True, blank=True)
    locality = models.ForeignKey(Locality, on_delete=models.SET_NULL, null=True, blank=True)
    # Area/landmark only — never store or show an exact customer address publicly.
    area_detail = models.CharField(max_length=200, blank=True,
                                   help_text="Landmark / area, not the full address")
    # Customer-shared current location at booking time. Shown only to the
    # assigned worker (navigate button) and admin, never publicly.
    latitude = models.FloatField(null=True, blank=True)
    longitude = models.FloatField(null=True, blank=True)
    preferred_date = models.DateField(null=True, blank=True)
    preferred_time = models.CharField(max_length=40, blank=True,
                                      help_text="e.g. 'Morning', '2–4 PM'")
    notes = models.TextField(blank=True)
    status = models.CharField(max_length=12, choices=STATUS_CHOICES, default=STATUS_REQUESTED)
    # 4-digit start code shown only to the customer when the worker taps
    # "Reached location"; worker enters it to start the service.
    start_code = models.CharField(max_length=4, blank=True, default="")
    # Porter-style assignment: nearest worker offered first; reject or
    # 60s timeout passes to next nearest. tried ids never re-offered.
    offered_at = models.DateTimeField(null=True, blank=True)
    tried_provider_ids = models.JSONField(default=list, blank=True)
    # Price shown on the problem card the customer tapped (e.g. Bathroom
    # fitting ₹479). Authoritative service charge for this booking.
    quoted_amount = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    provider_notes = models.TextField(blank=True)
    final_amount = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True,
                                       help_text="Amount the customer paid (filled at completion)")
    payment_method = models.CharField(max_length=10, blank=True,
                                      choices=[("cash", "Cash"), ("online", "Online")])
    payment_status = models.CharField(max_length=12, default="unpaid",
                                      choices=[("unpaid", "Unpaid"), ("pending", "Pending"),
                                               ("paid", "Paid"),
                                               ("refund_due", "Refund due")])
    # Admin/customer-care cancellation (worker calls care, customer cancels).
    cancel_reason = models.CharField(max_length=255, blank=True)
    cancelled_at = models.DateTimeField(null=True, blank=True)
    cancelled_by = models.CharField(max_length=120, blank=True)
    commission_percent = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True,
                                             help_text="Admin commission % saved on this booking")
    material_amount = models.DecimalField(max_digits=10, decimal_places=2, default=0,
                                          help_text="Parts/materials paid separately, no commission")
    commission_amount = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    worker_earning = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    review_token = models.CharField(max_length=32, unique=True, blank=True,
                                    default=_default_review_token)
    is_demo = models.BooleanField(default=False)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            # Pro app inbox + admin filters: bookings by provider/status, newest first.
            models.Index(fields=["provider", "status", "-created_at"],
                         name="booking_provider_status_idx"),
            models.Index(fields=["status", "-created_at"],
                         name="booking_status_idx"),
            models.Index(fields=["customer_phone", "-created_at"],
                         name="booking_phone_idx"),
        ]

    def __str__(self):
        return f"{self.ref_code} — {self.customer_name} → {self.provider}"

    def save(self, *args, **kwargs):
        if not self.ref_code:
            self.ref_code = _ref_code()
        if not self.review_token:
            self.review_token = secrets.token_urlsafe(16)[:32]
        super().save(*args, **kwargs)


class CustomerProfile(models.Model):
    """A registered customer: booking history, tracking, rebooking, reviews."""

    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name="customer_profile")
    phone = models.CharField(max_length=20, unique=True)
    is_blocked = models.BooleanField(default=False,
                                     help_text="Blocked by admin for misuse — cannot login or book")
    block_reason = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        name = self.user.get_full_name() or self.user.username
        return f"{name} ({self.phone})"


class Review(models.Model):
    """One review per booking, written via the booking's private review link."""

    booking = models.OneToOneField(Booking, on_delete=models.CASCADE, related_name="review")
    provider = models.ForeignKey(ProviderProfile, on_delete=models.CASCADE, related_name="reviews")
    customer_name = models.CharField(max_length=120)
    rating = models.PositiveSmallIntegerField(choices=[(i, i) for i in range(1, 6)])
    comment = models.TextField(blank=True)
    is_demo = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.rating}★ for {self.provider} ({self.customer_name})"

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        self.provider.refresh_rating()


class QRCode(models.Model):
    """Printable QR codes for apartments, shops, associations, localities..."""

    VENUE_APARTMENT = "apartment"
    VENUE_HOUSE = "house"
    VENUE_ASSOCIATION = "association"
    VENUE_SHOP = "shop"
    VENUE_OFFICE = "office"
    VENUE_LOCALITY = "locality"
    VENUE_OTHER = "other"
    VENUE_CHOICES = [
        (VENUE_APARTMENT, "Apartment"),
        (VENUE_HOUSE, "House"),
        (VENUE_ASSOCIATION, "Apartment association"),
        (VENUE_SHOP, "Shop"),
        (VENUE_OFFICE, "Office"),
        (VENUE_LOCALITY, "Local area"),
        (VENUE_OTHER, "Other"),
    ]

    name = models.CharField(max_length=160, help_text="e.g. 'Sobha Apartments — notice board'")
    slug = models.SlugField(max_length=80, unique=True, blank=True)
    venue_type = models.CharField(max_length=20, choices=VENUE_CHOICES, default=VENUE_OTHER)
    locality = models.ForeignKey(Locality, on_delete=models.SET_NULL, null=True, blank=True,
                                 help_text="Optional: QR landing page pre-selects this locality")
    service_category = models.ForeignKey(ServiceCategory, on_delete=models.SET_NULL, null=True, blank=True)
    notes = models.TextField(blank=True)
    image = models.ImageField(upload_to="qr/", blank=True, null=True, help_text="Generated QR PNG")
    scans = models.PositiveIntegerField(default=0)
    is_active = models.BooleanField(default=True)
    is_demo = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def save(self, *args, **kwargs):
        if not self.slug:
            base = slugify(self.name)[:60] or "qr"
            slug = base
            i = 2
            while QRCode.objects.filter(slug=slug).exclude(pk=self.pk).exists():
                slug = f"{base}-{i}"
                i += 1
            self.slug = slug
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.name} ({self.slug})"


class PlatformSettings(models.Model):
    """Singleton row (pk=1) holding the monetisation configuration."""

    REVENUE_LEAD_FEE = "lead_fee"
    REVENUE_COMMISSION = "commission"
    REVENUE_SUBSCRIPTION = "subscription"
    REVENUE_CHOICES = [
        (REVENUE_LEAD_FEE, "Lead fee — charge provider per accepted booking lead"),
        (REVENUE_COMMISSION, "Commission — % of completed job value"),
        (REVENUE_SUBSCRIPTION, "Subscription — flat monthly fee for premium listing"),
    ]

    revenue_model = models.CharField(max_length=20, choices=REVENUE_CHOICES, default=REVENUE_LEAD_FEE)
    lead_fee_amount = models.DecimalField(max_digits=8, decimal_places=2, default=49.00)
    commission_percent = models.DecimalField(max_digits=5, decimal_places=2, default=20.00)
    subscription_monthly = models.DecimalField(max_digits=8, decimal_places=2, default=499.00)
    currency = models.CharField(max_length=8, default="INR")
    support_phone = models.CharField(max_length=20, blank=True)
    # NammaWork's own UPI ID for customer/worker UPI payments. Blank until
    # owner sets it (admin settings or NAMMAWORK_UPI_ID env). Never a
    # personal phone number by default.
    upi_id = models.CharField(max_length=80, blank=True)
    upi_payee_name = models.CharField(max_length=80, blank=True, default="NammaWork")

    class Meta:
        verbose_name_plural = "platform settings"

    def __str__(self):
        return f"Platform settings ({self.get_revenue_model_display()})"

    @classmethod
    def get(cls) -> "PlatformSettings":
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj


class Earning(models.Model):
    """Money the platform has earned (or is owed) — the revenue ledger."""

    KIND_LEAD_FEE = "lead_fee"
    KIND_COMMISSION = "commission"
    KIND_SUBSCRIPTION = "subscription"
    KIND_ADJUSTMENT = "adjustment"
    KIND_CHOICES = [
        (KIND_LEAD_FEE, "Lead fee"),
        (KIND_COMMISSION, "Commission"),
        (KIND_SUBSCRIPTION, "Subscription"),
        (KIND_ADJUSTMENT, "Adjustment"),
    ]

    booking = models.ForeignKey(Booking, on_delete=models.SET_NULL, null=True, blank=True,
                                related_name="earnings")
    provider = models.ForeignKey(ProviderProfile, on_delete=models.CASCADE, related_name="charges")
    kind = models.CharField(max_length=20, choices=KIND_CHOICES)
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    note = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"₹{self.amount} {self.get_kind_display()} — {self.provider}"


class AICallNote(models.Model):
    """Notes from an AI-answered call (customer or worker).

    Flow (Lalith, 2026-12-16): AI picks the call, asks the problem,
    writes it down, tells the caller to wait 30 minutes, and the note is
    shared with the team + admin, who must act within that 30 minutes.
    """

    CALLER_CUSTOMER = "customer"
    CALLER_WORKER = "worker"
    CALLER_CHOICES = [(CALLER_CUSTOMER, "Customer"), (CALLER_WORKER, "Worker")]

    STATUS_NEW = "new"
    STATUS_IN_PROGRESS = "in_progress"
    STATUS_RESOLVED = "resolved"
    STATUS_CHOICES = [
        (STATUS_NEW, "New — waiting for team"),
        (STATUS_IN_PROGRESS, "Team is handling"),
        (STATUS_RESOLVED, "Resolved"),
    ]

    ref_code = models.CharField(max_length=16, unique=True, default=_default_ref_code)
    caller_type = models.CharField(max_length=10, choices=CALLER_CHOICES)
    caller_name = models.CharField(max_length=120, blank=True)
    caller_phone = models.CharField(max_length=20)
    problem = models.TextField(help_text="What the AI wrote down from the call")
    transcript = models.TextField(blank=True, help_text="Full call transcript, if available")
    booking_ref = models.CharField(max_length=16, blank=True,
                                   help_text="Related booking NMW code, if the caller gave one")
    channel = models.CharField(
        max_length=20, default="app_voice",
        choices=[("app_voice", "App AI call"), ("app_text", "App typed"),
                 ("phone", "Phone call (telephony)")])
    status = models.CharField(max_length=12, choices=STATUS_CHOICES, default=STATUS_NEW)
    assigned_to = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                                    related_name="ai_call_notes",
                                    help_text="Team member handling this note")
    team_notes = models.TextField(blank=True)
    promised_by = models.DateTimeField(
        help_text="Caller was told to wait 30 minutes — team must act by this time")
    resolved_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["status", "promised_by"], name="aicall_status_sla_idx"),
            models.Index(fields=["caller_phone", "-created_at"], name="aicall_phone_idx"),
        ]

    def __str__(self):
        return f"{self.ref_code} — {self.caller_type} {self.caller_phone}: {self.problem[:60]}"

    @property
    def is_overdue(self):
        from django.utils import timezone
        return self.status != self.STATUS_RESOLVED and timezone.now() > self.promised_by


class WalletEntry(models.Model):
    """Worker commission wallet ledger. Positive = NammaWork owes worker,
    negative = worker owes NammaWork commission (cash jobs)."""
    provider = models.ForeignKey(ProviderProfile, on_delete=models.CASCADE,
                                 related_name="wallet_entries")
    booking = models.ForeignKey(Booking, on_delete=models.SET_NULL, null=True, blank=True,
                                related_name="wallet_entries")
    entry_type = models.CharField(max_length=64)
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    note = models.CharField(max_length=200, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]


class PaymentTransaction(models.Model):
    """UPI payment (online job / pay dues / refund). Marked paid only by
    finance verifying the UTR against the bank, or a signed webhook from
    the self-hosted UPI gateway. UTR/gateway id unique = duplicate-safe."""
    PURPOSE_CHOICES = [("online_job", "Online job"), ("pay_dues", "Pay dues"),
                       ("refund", "Refund")]
    STATUS_CHOICES = [("created", "Created"), ("utr_review", "UTR submitted, verifying"),
                      ("paid", "Paid"), ("failed", "Failed"),
                      ("refunded", "Refunded")]
    purpose = models.CharField(max_length=12, choices=PURPOSE_CHOICES)
    booking = models.ForeignKey(Booking, on_delete=models.SET_NULL, null=True, blank=True,
                                related_name="payment_transactions")
    provider = models.ForeignKey(ProviderProfile, on_delete=models.SET_NULL, null=True,
                                 blank=True, related_name="payment_transactions")
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    status = models.CharField(max_length=12, choices=STATUS_CHOICES, default="created")
    utr = models.CharField(max_length=40, unique=True, null=True, blank=True,
                           help_text="Customer/worker-submitted UPI UTR, pending verification")
    verification_method = models.CharField(max_length=20, blank=True,
                                           help_text="manual_utr or upi_gateway")
    gateway_txn_id = models.CharField(max_length=80, unique=True, null=True, blank=True)
    order_id = models.CharField(max_length=80, unique=True)
    # Gateway that collected this payment: upi (QR+UTR) or cashfree.
    gateway = models.CharField(max_length=20, default="upi")
    payment_session_id = models.CharField(max_length=200, blank=True)
    # Marketplace split recorded per transaction: worker 80% of service
    # (+100% materials), FastFix 20% commission. Null on legacy rows.
    worker_amount = models.DecimalField(max_digits=10, decimal_places=2,
                                        null=True, blank=True)
    commission_amount = models.DecimalField(max_digits=10, decimal_places=2,
                                            null=True, blank=True)
    # Easy Split settlement: none = normal order (wallet credit),
    # pending/settled = worker share goes direct to bank, no wallet credit.
    split_status = models.CharField(
        max_length=12, default="none",
        choices=[("none", "No split"), ("pending", "Split pending settlement"),
                 ("settled", "Settled to worker bank"), ("failed", "Split failed")])
    vendor_id = models.CharField(max_length=80, blank=True)
    settlement_id = models.CharField(max_length=120, blank=True)
    settlement_utr = models.CharField(max_length=60, blank=True)
    settled_at = models.DateTimeField(null=True, blank=True)
    is_test = models.BooleanField(default=True)
    note = models.CharField(max_length=200, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]


class PayoutRequest(models.Model):
    """Worker withdrawal. Amount is held in wallet at request time so it
    cannot be withdrawn twice. Finance records UTR when paid."""
    STATUS_CHOICES = [("requested", "Requested"),
                      ("processing", "Processing"), ("paid", "Paid"),
                      ("rejected", "Rejected")]
    provider = models.ForeignKey(ProviderProfile, on_delete=models.CASCADE,
                                 related_name="payout_requests")
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    upi_id = models.CharField(max_length=80)
    status = models.CharField(max_length=12, choices=STATUS_CHOICES, default="requested")
    method = models.CharField(max_length=10, blank=True, default="manual")
    beneficiary_id = models.CharField(max_length=50, blank=True)
    transfer_id = models.CharField(max_length=40, blank=True)
    cf_transfer_id = models.CharField(max_length=60, blank=True)
    cf_status = models.CharField(max_length=40, blank=True)
    razorpay_payout_id = models.CharField(max_length=60, blank=True, db_index=True)
    razorpay_status = models.CharField(max_length=40, blank=True)
    utr = models.CharField(max_length=40, blank=True)
    note = models.CharField(max_length=200, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]


class Notification(models.Model):
    """In-app notification for customer (by phone) or worker (provider)."""
    audience = models.CharField(max_length=10, choices=[("customer","Customer"),("worker","Worker")], db_index=True)
    phone = models.CharField(max_length=20, blank=True, db_index=True)
    provider = models.ForeignKey(ProviderProfile, null=True, blank=True, on_delete=models.CASCADE, related_name="notifications")
    title = models.CharField(max_length=160)
    body = models.CharField(max_length=300, blank=True)
    booking_ref = models.CharField(max_length=30, blank=True)
    is_read = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    class Meta:
        ordering = ["-created_at"]


class Complaint(models.Model):
    """Customer/worker complaint ticket handled by admin/support."""
    STATUS_OPEN = "open"
    STATUS_IN_PROGRESS = "in_progress"
    STATUS_RESOLVED = "resolved"
    STATUS_CHOICES = [(STATUS_OPEN, "Open"), (STATUS_IN_PROGRESS, "In progress"),
                      (STATUS_RESOLVED, "Resolved")]

    booking = models.ForeignKey(Booking, on_delete=models.SET_NULL, null=True,
                                blank=True, related_name="complaints")
    provider = models.ForeignKey(ProviderProfile, on_delete=models.SET_NULL,
                                 null=True, blank=True, related_name="complaints")
    customer_name = models.CharField(max_length=120, blank=True)
    customer_phone = models.CharField(max_length=20, blank=True, db_index=True)
    category = models.CharField(max_length=60, blank=True,
                                help_text="e.g. late, rude, price, quality, misuse")
    message = models.TextField()
    status = models.CharField(max_length=12, choices=STATUS_CHOICES,
                              default=STATUS_OPEN)
    assigned_to = models.ForeignKey(User, on_delete=models.SET_NULL, null=True,
                                    blank=True, related_name="complaints")
    resolution = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["status", "-created_at"],
                                name="complaint_status_idx")]

    def __str__(self):
        return f"Complaint #{self.pk} ({self.status}) {self.customer_phone}"


class NotificationLog(models.Model):
    """Every admin notification send attempt, honest about delivery.

    App channel creates real Notification rows (status sent_app).
    SMS/WhatsApp have no provider configured yet, so those rows stay
    status=not_configured and must never be shown as sent.
    """
    CHANNEL_CHOICES = [("app", "App"), ("sms", "SMS"), ("whatsapp", "WhatsApp")]
    STATUS_CHOICES = [("sent_app", "Sent in app"),
                      ("not_configured", "Not sent — provider not configured"),
                      ("failed", "Failed")]

    channel = models.CharField(max_length=10, choices=CHANNEL_CHOICES)
    audience = models.CharField(max_length=30,
                                help_text="worker / customer / all_workers / all_customers")
    target = models.CharField(max_length=120, blank=True,
                              help_text="Worker name/id or customer phone, if single")
    title = models.CharField(max_length=160)
    body = models.CharField(max_length=500, blank=True)
    status = models.CharField(max_length=16, choices=STATUS_CHOICES)
    detail = models.CharField(max_length=255, blank=True)
    sent_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True,
                                blank=True, related_name="notification_logs")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]


class AdminRole(models.Model):
    """Team role for a staff user. Superuser is owner implicitly."""
    ROLE_OWNER = "owner"
    ROLE_VERIFIER = "verifier"
    ROLE_SUPPORT = "support"
    ROLE_FINANCE = "finance"
    ROLE_CHOICES = [(ROLE_OWNER, "Owner"), (ROLE_VERIFIER, "Verifier"),
                    (ROLE_SUPPORT, "Support"), (ROLE_FINANCE, "Finance")]

    user = models.OneToOneField(User, on_delete=models.CASCADE,
                                related_name="admin_role")
    role = models.CharField(max_length=12, choices=ROLE_CHOICES,
                            default=ROLE_SUPPORT)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"{self.user.username}: {self.role}"


class AdminTwoFactor(models.Model):
    """TOTP two-factor login for a staff user. Secret stored encrypted."""
    user = models.OneToOneField(User, on_delete=models.CASCADE,
                                related_name="admin_two_factor")
    secret_encrypted = models.CharField(max_length=512, blank=True)
    enabled = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)


class AdminAuditLog(models.Model):
    """Who approved / edited / paid what, for owner review."""
    actor = models.ForeignKey(User, on_delete=models.SET_NULL, null=True,
                              blank=True, related_name="admin_audit_logs")
    actor_name = models.CharField(max_length=120, blank=True)
    action = models.CharField(max_length=60, db_index=True)
    target_type = models.CharField(max_length=40, blank=True)
    target_id = models.CharField(max_length=60, blank=True)
    details = models.CharField(max_length=500, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["action", "-created_at"],
                                name="audit_action_idx")]


class WorkerLoginPhoto(models.Model):
    """Live selfie taken at every worker login (crime-safety record).
    Stored as base64 JPEG in DB (no public media URL); admin API only."""
    provider = models.ForeignKey(ProviderProfile, on_delete=models.CASCADE,
                                 related_name="login_photos")
    image_base64 = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
