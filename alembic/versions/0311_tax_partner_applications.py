"""Authorized private tax-season application staging and source consent evidence."""
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID

from alembic import op

revision = "0311_tax_partner_applications"
down_revision = "0310_partner_file_compensation"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('tax_partner_application_drafts',
        sa.Column('id', UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column('company_id', UUID(as_uuid=True), sa.ForeignKey('referral_partner_companies.id', ondelete='RESTRICT'), nullable=False),
        sa.Column('created_by_user_id', UUID(as_uuid=True), sa.ForeignKey('users.id', ondelete='RESTRICT'), nullable=False),
        sa.Column('revision', sa.Integer(), nullable=False),
        sa.Column('source_revision', sa.Integer(), nullable=False),
        sa.Column('status', sa.String(20), nullable=False),
        sa.Column('client', JSONB(), nullable=False),
        sa.Column('fields', JSONB(), nullable=False),
        sa.Column('field_sources', JSONB(), nullable=False),
        sa.Column('prefill_status', sa.String(20), nullable=False),
        sa.Column('suggestions', JSONB(), nullable=False),
        sa.Column('warnings', JSONB(), nullable=False),
        sa.Column('review', JSONB(), nullable=True),
        sa.Column('job_token', UUID(as_uuid=True), nullable=True),
        sa.Column('job_expires_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('job_attempts', sa.Integer(), nullable=False),
        sa.Column('idempotency_key', UUID(as_uuid=True), nullable=False),
        sa.Column('request_fingerprint', sa.String(64), nullable=False),
        sa.Column('submit_key', UUID(as_uuid=True), nullable=True),
        sa.Column('submit_fingerprint', sa.String(64), nullable=True),
        sa.Column('submission', JSONB(), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('purged_at', sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint('company_id', 'idempotency_key', name='uq_tax_application_create'),
    )
    op.create_index('ix_tax_application_pending', 'tax_partner_application_drafts', ['prefill_status', 'updated_at'])
    op.create_index('ix_tax_partner_application_drafts_company_id', 'tax_partner_application_drafts', ['company_id'])
    op.create_index('ix_tax_partner_application_drafts_expires_at', 'tax_partner_application_drafts', ['expires_at'])
    op.create_table('tax_partner_consents',
        sa.Column('id', UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column('draft_id', UUID(as_uuid=True), sa.ForeignKey('tax_partner_application_drafts.id', ondelete='RESTRICT'), nullable=True),
        sa.Column('company_id', UUID(as_uuid=True), sa.ForeignKey('referral_partner_companies.id', ondelete='RESTRICT'), nullable=False),
        sa.Column('version', sa.Integer(), nullable=False),
        sa.Column('source', sa.String(40), nullable=False),
        sa.Column('snapshot', JSONB(), nullable=False),
        sa.Column('identity_digest', sa.String(64), nullable=False),
        sa.Column('profile_identity_digest', sa.String(64), nullable=True),
        sa.Column('recorded_by_user_id', UUID(as_uuid=True), sa.ForeignKey('users.id', ondelete='RESTRICT'), nullable=False),
        sa.Column('recorded_by_role', sa.String(50), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('revoked_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('revocation_reason', sa.String(1000), nullable=True),
        sa.Column('intake_id', UUID(as_uuid=True), sa.ForeignKey('public_underwriting_intakes.id', ondelete='RESTRICT'), nullable=True),
        sa.Column('profile_id', UUID(as_uuid=True), sa.ForeignKey('application_profiles.id', ondelete='RESTRICT'), nullable=True),
        sa.UniqueConstraint('profile_id', 'version', name='uq_tax_profile_consent_version'),
        sa.UniqueConstraint('draft_id', 'version', name='uq_tax_application_consent_version'),
    )
    op.create_index('ix_tax_partner_consents_draft_id', 'tax_partner_consents', ['draft_id'])
    op.create_index('ix_tax_partner_consents_intake_id', 'tax_partner_consents', ['intake_id'])
    op.create_index('ix_tax_partner_consents_profile_id', 'tax_partner_consents', ['profile_id'])
    op.create_table('tax_partner_staged_files',
        sa.Column('id', UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column('draft_id', UUID(as_uuid=True), sa.ForeignKey('tax_partner_application_drafts.id', ondelete='RESTRICT'), nullable=False),
        sa.Column('file_name', sa.String(255), nullable=False),
        sa.Column('content_type', sa.String(180), nullable=False),
        sa.Column('size_bytes', sa.BigInteger(), nullable=False),
        sa.Column('s3_key', sa.String(1024), nullable=False),
        sa.Column('original_upload_key', sa.String(1024), nullable=True),
        sa.Column('s3_version_id', sa.String(256), nullable=True),
        sa.Column('content_hash', sa.String(64), nullable=True),
        sa.Column('upload_status', sa.String(20), nullable=False),
        sa.Column('analysis_status', sa.String(20), nullable=False),
        sa.Column('analysis', JSONB(), nullable=True),
        sa.Column('parent_file_id', UUID(as_uuid=True), sa.ForeignKey('tax_partner_staged_files.id', ondelete='RESTRICT'), nullable=True),
        sa.Column('entry_path', sa.String(700), nullable=True),
        sa.Column('idempotency_key', UUID(as_uuid=True), nullable=True),
        sa.Column('uploaded_by_user_id', UUID(as_uuid=True), sa.ForeignKey('users.id', ondelete='RESTRICT'), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('received_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('excluded_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('promoted_file_id', UUID(as_uuid=True), sa.ForeignKey('bucket_files.id', ondelete='RESTRICT'), nullable=True),
        sa.Column('purged_at', sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint('parent_file_id', 'entry_path', name='uq_tax_application_zip_entry'),
        sa.UniqueConstraint('draft_id', 'idempotency_key', name='uq_tax_application_upload'),
    )
    op.create_index('ix_tax_partner_staged_files_draft_id', 'tax_partner_staged_files', ['draft_id'])
    op.create_table('tax_partner_application_events',
        sa.Column('id', UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column('draft_id', UUID(as_uuid=True), sa.ForeignKey('tax_partner_application_drafts.id', ondelete='RESTRICT'), nullable=True),
        sa.Column('actor_user_id', UUID(as_uuid=True), sa.ForeignKey('users.id', ondelete='SET NULL'), nullable=True),
        sa.Column('action', sa.String(50), nullable=False),
        sa.Column('details', JSONB(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index('ix_tax_partner_application_events_draft_id', 'tax_partner_application_events', ['draft_id'])
    op.add_column("professional_partner_applications", sa.Column("campaign_key", sa.String(80)))


def downgrade():
    op.drop_column("professional_partner_applications", "campaign_key")
    op.drop_table('tax_partner_application_events')
    op.drop_table('tax_partner_staged_files')
    op.drop_table('tax_partner_consents')
    op.drop_table('tax_partner_application_drafts')
