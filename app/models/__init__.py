# ruff: noqa: I001
"""ORM models â€” single import surface so Alembic autogenerate sees everything."""

from app.capital_partners import (
    models as capital_partners_models,  # noqa: F401  (Capital Partners â€” isolated cp_* tables)
)
from app.dealer_os import (
    models as dealer_os_models,  # noqa: F401  (Dealer OS â€” isolated dos_* tables)
)
from app.models.activity import Activity  # noqa: F401
from app.models.servicing_contract import ServicingContract  # noqa: F401
from app.models.loan_collection import LoanCollectionPolicy, LoanCollectionNotification, LoanLateFee  # noqa: F401
from app.models.message_send import MessageSend  # noqa: F401
from app.models.communication_dispatch import CommunicationDispatch  # noqa: F401
from app.models.connection_event import ConnectionEvent  # noqa: F401
from app.models.loan_economics import LoanFeePolicy, ServicingClientCredit  # noqa: F401
from app.models.resource_assessment import ResourceAssessment  # noqa: F401
from app.models.secure_ssn import SecureSsn, SecureSsnAccess  # noqa: F401
from app.models.quidity_submission import (  # noqa: F401
    QuidityDeliveryEvent,
    QuidityDocumentManifest,
    QuidityDocumentSendBatch,
    QuidityDocumentTransfer,
    QuiditySubmission,
)
from app.models.operator_attention import OperatorAttentionControl, OperatorAttentionEvent  # noqa: F401
from app.models.document_file_version import DocumentFileVersion  # noqa: F401
from app.models.admin_activity import AdminActivitySeen, AdminDigestState  # noqa: F401
from app.models.agent_reassignment_audit import AgentReassignmentAudit  # noqa: F401
from app.models.agent_task import AgentTask  # noqa: F401
from app.models.agreement_counterparty import AgreementCounterparty  # noqa: F401
from app.models.ai_agent import (  # noqa: F401
    AIAgent,
    AIAgentExitRules,
    AIAgentGoal,
    AIAgentKnowledgeLink,
    AIAgentLead,
    AIAgentMessage,
    AIAgentPlaybook,
    AIAgentShowingGuide,
    AIAgentTargeting,
    AIAgentTestScenario,
    AIAgentTrainingMessage,
    AIAgentTrainingSession,
    AIVoiceProfile,
)
from app.models.ai_audit_event import AIAuditEvent  # noqa: F401
from app.models.ai_cadence_rule import AICadenceRule  # noqa: F401
from app.models.ai_chat_thread import AIChatMessage, AIChatThread  # noqa: F401
from app.models.ai_feedback import AIFeedback  # noqa: F401
from app.models.ai_knowledge_document import AIKnowledgeDocument  # noqa: F401
from app.models.ai_modify_correction import AIModifyCorrection  # noqa: F401
from app.models.ai_outreach_event import AIOutreachEvent  # noqa: F401
from app.models.ai_playbook import AICollectionRequirement, AIPlaybookTemplate  # noqa: F401
from app.models.ai_task import AITask  # noqa: F401
from app.models.ai_task_assignment import AITaskAssignment  # noqa: F401
from app.models.ai_token_usage import AITokenUsage  # noqa: F401
from app.models.ai_usage_event import AIUsageEvent  # noqa: F401
from app.models.analysis_run import AnalysisRun  # noqa: F401
from app.models.app_settings import AppSettings  # noqa: F401
from app.models.google_spend import GoogleSpendCache  # noqa: F401
from app.models.meta_spend import MetaAdsManagerDay, MetaSpendCache  # noqa: F401
from app.models.ultraflex_search import SearchDay, SearchWindow  # noqa: F401
from app.models.application_profile import (  # noqa: F401
    ApplicationBankConsent,
    ApplicationCollectionTask,
    ApplicationExtractedFact,
    ApplicationOwner,
    ApplicationPlaidItem,
    ApplicationProgramRequirementOverride,
    ApplicationProgramSelection,
    ApplicationProfile,
    ApplicationRequirementEvidence,
    ApplicationRequirementResponse,
    ApplicationRequirementState,
    ApplicationRoomDelivery,
    ApplicationTaxonomyEntry,
    ApplicationVerificationInvitation,
    FundingCategory,
    PlaidAssetReport,
)
from app.models.application_offer_delivery import (  # noqa: F401
    ApplicationOfferDelivery,
    ApplicationOfferDeliveryItem,
)
from app.models.application_terms import (  # noqa: F401
    ApplicationTermSheet,
    ApplicationTermSheetDelivery,
)
from app.models.billing import (  # noqa: F401
    BillableExpense,
    ChargeAttempt,
    ClientPaymentMethod,
    ESignEvent,
    PaymentAuthorization,
)
from app.models.booking_settings import BookingSettings, BookingSlugAlias  # noqa: F401
from app.models.broker import Broker  # noqa: F401
from app.models.business_financial_statement import BusinessFinancialStatement  # noqa: F401
from app.models.bucket import (  # noqa: F401
    Bucket,
    BucketActivityLog,
    BucketAIActionItem,
    BucketAIChatAction,
    BucketAIMessage,
    BucketAIReview,
    BucketDocumentSignature,
    BucketDocumentTemplate,
    BucketFile,
    BucketFileAnalysis,
    BucketFileAnnotation,
    BucketNote,
    BucketRequestedDocument,
    BucketShare,
    BucketUploadLink,
    BucketVendorAccess,
)
from app.models.booking_notification import (  # noqa: F401
    BookingDeliveryEffect,
    BookingDeliveryOperation,
    BookingNotification,
    BookingNotificationReminder,
)
from app.models.capital_partner_application import (  # noqa: F401
    APPLICATION_STATUSES,
    CapitalPartnerApplication,
)
from app.models.capital_readiness import (  # noqa: F401
    ApplicationAddBackVerification,
    ApplicationCapitalReadinessSnapshot,
    ApplicationCapitalReadinessAction,
    ApplicationFinancialPeriod,
    CapitalReadinessPolicyVersion,
    CapitalReadinessReview,
    ProfitabilityAssessment,
)
from app.models.client import Client  # noqa: F401
from app.models.client_ai_plan import ClientAIPlan  # noqa: F401
from app.models.client_property import ClientProperty  # noqa: F401
from app.models.client_requirement_status import ClientRequirementStatus  # noqa: F401
from app.models.closing_cost_tier import ClosingCostTier  # noqa: F401
from app.models.contract_agreement import ContractAgreement  # noqa: F401
from app.models.credit_pull import CreditPull  # noqa: F401
from app.models.deal import Deal  # noqa: F401
from app.models.deal_chat_message import DealChatMessage  # noqa: F401
from app.models.deal_registration import DealRegistration  # noqa: F401
from app.models.dealer_intake_login import DealerIntakeLoginChallenge  # noqa: F401
from app.models.dealer_prospect import (  # noqa: F401
    DealerProspect,
    DealerProspectActivity,
    DealerProspectOutcomeDefinition,
    DealerProspectStageDefinition,
)
from app.models.dealer_lead_channel_seen import DealerLeadChannelSeen  # noqa: F401
from app.models.device_token import DeviceToken  # noqa: F401
from app.models.document import Document  # noqa: F401
from app.models.document_analysis_result import DocumentAnalysisResult  # noqa: F401
from app.models.email_draft import EmailDraft  # noqa: F401
from app.models.email_message import EmailMessage  # noqa: F401
from app.models.event import CalendarEvent  # noqa: F401
from app.models.funding_request import FundingRequestChange  # noqa: F401
from app.models.fix_flip_scenario import FixFlipScenario  # noqa: F401
from app.models.form_pdf_refresh import FormPdfRefresh  # noqa: F401
from app.models.fred_observation import FredObservation  # noqa: F401
from app.models.funding_program import (  # noqa: F401
    ApplicationEvidencePolicySelection,
    ApplicationRequirementEvidenceDecision,
    FundingProgramCatalog,
    FundingProgramCommercialTerms,
    FundingProgramScope,
)
from app.models.google_account import GoogleAccount  # noqa: F401
from app.models.hud import HudLineItem  # noqa: F401
from app.models.hud_share_link import HudShareLink  # noqa: F401
from app.models.legal_acceptance import LegalAcceptance  # noqa: F401
from app.models.lender import Lender  # noqa: F401
from app.models.arf_channel import (  # noqa: F401
    ARFChannelConfiguration,
    ARFReferral,
    ApplicationAssessmentSnapshot,
)
from app.models.submission_batch import (  # noqa: F401
    LenderOffering,
    LenderSubmission,
    LenderSubmissionEvent,
    SubmissionBatch,
)
from app.models.lender_package import (  # noqa: F401
    LenderPackage,
    LenderPackageDocument,
    LenderPackageEvent,
    LenderPackageRecipient,
    LenderTerm,
    LenderUser,
)
from app.models.lender_spread import LenderSpread  # noqa: F401
from app.models.lending_handoff_packet import LendingHandoffPacket  # noqa: F401
from app.models.loan import Loan  # noqa: F401
from app.models.loan_chat_message import LoanChatMessage  # noqa: F401
from app.models.loan_instruction import LoanInstruction  # noqa: F401
from app.models.loan_participant import LoanParticipant  # noqa: F401
from app.models.loan_scenario import LoanScenario  # noqa: F401
from app.models.message import Message  # noqa: F401
from app.models.financial_form_link import FinancialFormLink  # noqa: F401
from app.models.debt_paydown_snapshot import DebtPaydownSnapshot  # noqa: F401
from app.models.file_event import FileEvent  # noqa: F401
from app.models.file_team_member import FileTeamMember  # noqa: F401
from app.models.merchant_processing_offer import MerchantProcessingOffer  # noqa: F401
from app.models.working_capital_review import WorkingCapitalReview  # noqa: F401
from app.models.working_capital_alert import WorkingCapitalAlert  # noqa: F401
from app.models.pipeline_follow_up import PipelineFollowUp  # noqa: F401
from app.models.financial_statement import (  # noqa: F401
    FinancialStatement,
    FinancialStatementOwner,
)
from app.models.financial_worksheet import (  # noqa: F401
    FinancialFormLinkSheet,
    FinancialWorksheet,
)
from app.models.financial_worksheet_edit import FinancialWorksheetEdit  # noqa: F401
from app.models.financial_debt_evidence import FinancialDebtEvidence  # noqa: F401
from app.models.financial_form_version import FinancialFormFamily, FinancialFormDraft, FinancialFormVersion, FinancialFormImport  # noqa: F401
from app.models.client_form import ClientForm, ClientFormVersion  # noqa: F401
from app.models.form_signing import FormSigningSession  # noqa: F401
from app.models.inline_image import InlineImage  # noqa: F401
from app.models.message_attachment import MessageAttachment  # noqa: F401
from app.models.notification import Notification  # noqa: F401
from app.models.operator_file import BucketIntakeLink, BucketIntakeLinkFile  # noqa: F401
from app.models.payments import (  # noqa: F401
    AchMandate,
    ActualFundingConfirmation,
    BankDirectFeeReceipt,
    FeeAllocationVersion,
    FeeObligation,
    FeeObligationLine,
    PaymentAuditEvent,
    PaymentDebitNotice,
    PaymentFundingSource,
    PaymentInstallment,
    PaymentRefund,
    PaymentServicingAuthority,
    PaymentTransfer,
    PaymentTransferEvent,
    PlaidTransferCursor,
    PrivateFundingPaymentPlan,
)
from app.models.email_marketing import MarketingCampaign, MarketingDelivery, MarketingEnrollment, MarketingSubscriber  # noqa: F401
from app.models.prequal_request import PrequalRequest  # noqa: F401
from app.models.prospect_outreach import (  # noqa: F401
    DealerProspectEmailDraft,
    DealerProspectEmailDraftAsset,
    DealerProspectInboundReply,
    EmailSuppression,
    MarketingCollateralAsset,
    MarketingCollateralAssetEvent,
    MarketingCollateralBundle,
    MarketingCollateralBundleItem,
    ProspectOutreachProfile,
)
from app.models.professional_partner_application import ProfessionalPartnerApplication  # noqa: F401
from app.models.production_package import (  # noqa: F401
    ProductionPackage,
    ProductionPackageRevision,
    ProductionPackageShareLink,
    ProductionPackageSignature,
    ProductionTermSheet,
)
from app.models.property_intelligence import PropertyIntelligenceSnapshot  # noqa: F401
from app.models.provider_secret import ProviderSecret  # noqa: F401
from app.models.lead_alerts import LeadAlertDelivery, LeadAlertPreference  # noqa: F401
from app.models.provider_usage_event import ProviderUsageEvent  # noqa: F401
from app.models.public_contract_sign_session import PublicContractSignSession  # noqa: F401
from app.models.public_underwriting_intake import (  # noqa: F401
    PublicUnderwritingIntake,
    PublicUnderwritingIntakeArtifact,
    PublicUnderwritingIntakeEmailSend,
)
from app.models.rate_sheet import RateSheetEntry  # noqa: F401
from app.models.referral_partner_company import ReferralPartnerCompany  # noqa: F401
from app.models.regional_manager import RegionalManagerAgent  # noqa: F401
from app.models.sms_message import SmsMessage  # noqa: F401
from app.models.stored_signature import StoredSignature  # noqa: F401
from app.models.sms_opt_out import SmsOptOut  # noqa: F401
from app.models.user import User  # noqa: F401
from app.models.user_access import UserAccessEvent, UserLoanAccess, UserProductAccess  # noqa: F401
from app.models import loan_portal_payments  # noqa: F401
from app.models import loan_portal  # noqa: F401
from app.models import loan_document_release  # noqa: F401
from app.models.vector_log import VectorLog  # noqa: F401

from app.models.chatgpt_product_feed import ChatGPTFeedConfig, ChatGPTFeedRun  # noqa: F401
from app.models.coverage_closing import CoverageClosing  # noqa: F401
from app.models.financing_plan import FinancingPlanRevision  # noqa: F401
from app.models.middesk_prefill_cache import MiddeskPrefillCacheEntry, MiddeskPrefillSnapshot  # noqa: F401
from app.models.ez_term_draft import EzTermDraft  # noqa: F401
from app.models.field_desk_handoff import FieldDeskHandoff  # noqa: F401
from app.models.ultraflex_draft import UltraFlexDraft  # noqa: F401
from app.models import concierge  # noqa: F401
from app.models import whatsapp_credit  # noqa: F401
from app.models.ultraflex_owner_authorization import UltraFlexOwnerAuthorization  # noqa: F401
from app.models.coverage_plan_package import CoveragePlanPackage  # noqa: F401
from app.models.funding_opportunity import FundingOpportunityEvaluation, FundingOpportunityState  # noqa: F401
from app.models.partner_client_authority import PartnerClientAuthority  # noqa: F401
from app.models import partner_file_comment  # noqa: F401
from app.models import partner_workspace  # noqa: F401
from app.models import tax_partner_application  # noqa: F401
from app.models import tax_partner_network  # noqa: F401
from app.capital_partners.loan_models import CpLoanAccess, CpLoanFile  # noqa: F401

from app.models.blueprint import BlueprintSnapshot, BlueprintDelivery  # noqa: F401
from app.models.middesk_ucc_tracking import MiddeskUccRevision  # noqa: F401
from app.models.middesk_verify import MiddeskVerifyAccess, MiddeskVerifyEvent, MiddeskVerifyRun  # noqa: F401
from app.models.middesk_sandbox import (  # noqa: F401
    MiddeskSandboxCheck,
    MiddeskSandboxEvent,
    MiddeskSandboxMonitor,
    MiddeskSandboxRun,
)
from app.services import connection_event_capture  # noqa: F401  (transactional Plaid outbox)
