# user_views.py - Views for user-side functionality
from rest_framework import generics, status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.permissions import AllowAny
from service_app.views import IsAdminPermission
from django.shortcuts import get_object_or_404
from django.db import transaction
from django.db.models import Q, Prefetch, Sum, F, Count
from decimal import Decimal
from datetime import timedelta
from django.utils import timezone
from service_app.models import ServiceSettings
from service_app.models import (
    Service, Package, Feature, PackageFeature, Location,
    Question, QuestionOption, SubQuestion, GlobalSizePackage,
    ServicePackageSizeMapping, QuestionPricing, OptionPricing, SubQuestionPricing,QuantityDiscount, AddOnService,Coupon, ServiceBundle
)
from .models import (
    CustomerSubmission, CustomerServiceSelection, CustomerQuestionResponse,
    CustomerOptionResponse, CustomerSubQuestionResponse, CustomerMeasurementResponse,
    CustomerPackageQuote, SubmissionAddOn, CustomerAvailability, SubmissionImage,
)
from .serializers import (
    LocationPublicSerializer, ServicePublicSerializer, PackagePublicSerializer,
    QuestionPublicSerializer, GlobalSizePackagePublicSerializer,CouponSerializer,
    CustomerSubmissionCreateSerializer, CustomerSubmissionDetailSerializer,AddOnServiceSerializer,
    ServiceQuestionResponseSerializer, PricingCalculationRequestSerializer,SubmitFinalQuoteSerializer,SubmissionAddOnSerializer,
    ConditionalQuestionRequestSerializer, CustomerPackageQuoteSerializer,ConditionalQuestionResponseSerializer,ServiceResponseSubmissionSerializer,CustomerAvailabilitySerializer,MultipleAvailabilitySerializer,SubmissionNotesUpdateSerializer,SubmissionImageSerializer, ApplyBundleSerializer
)

from service_app.serializers import GlobalSizePackageSerializer


from quote_app.helpers import (
    create_or_update_ghl_contact,
    add_quote_drafted_tag_to_ghl,
    sync_ghl_contact_tags_for_submission_status,
    upload_file_to_ghl_media,
    delete_file_from_ghl_media,
)
from quote_app.pricing_utils import (
    build_bundle_preview,
    clear_bundle_if_invalid,
    find_matching_bundles,
    recalculate_submission_totals,
    submission_pricing_ready,
    bundle_matches_submission,
    get_submission_service_ids,
    compute_services_total,
)
from quote_app.package_selection import sync_package_selections
from quote_app.recurring_pricing import (
    get_recurring_settings,
    load_override_options,
    build_recurring_question_responses,
)

# Step 1: Get initial data (locations, services, size ranges)
class InitialDataView(APIView):
    """Get initial data for the quote form"""
    permission_classes = [AllowAny]
    
    def get(self, request):
        property_type = request.query_params.get('property_type')  # ?property_type=<uuid>

        locations = Location.objects.filter(is_active=True).order_by('name')
        services = Service.objects.filter(is_active=True).order_by('order', 'name')

        size_ranges = GlobalSizePackage.objects.all().order_by('order', 'min_sqft')
        if property_type:
            size_ranges = size_ranges.filter(property_type__name=property_type)

        return Response({
            'locations': LocationPublicSerializer(locations, many=True).data,
            'services': ServicePublicSerializer(services, many=True).data,
            'size_ranges': GlobalSizePackagePublicSerializer(size_ranges, many=True).data,
        })

# Step 2: Create customer submission
class CustomerSubmissionCreateView(generics.CreateAPIView):
    """Create a new customer submission"""
    queryset = CustomerSubmission.objects.all()
    serializer_class = CustomerSubmissionCreateSerializer
    permission_classes = [AllowAny]

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        submission = serializer.save()
        
        # Add "quote drafted" tag to GHL contact
        if not submission.is_on_the_go:
            add_quote_drafted_tag_to_ghl(submission)
        
        return Response({
            "submission_id": str(submission.id),
            "message": "Customer information saved successfully"
        }, status=status.HTTP_201_CREATED)

# Step 3: Add services to submission
class AddServicesToSubmissionView(APIView):
    """Add selected services to customer submission"""
    permission_classes = [AllowAny]
    
    def post(self, request, submission_id):
        submission = get_object_or_404(CustomerSubmission, id=submission_id)
        service_ids = request.data.get('service_ids', [])
        
        if not service_ids:
            return Response({'error': 'No services selected'}, status=status.HTTP_400_BAD_REQUEST)
        
        try:
            with transaction.atomic():
                # Clear existing selections
                # submission.customerserviceselection_set.all().delete()
                CustomerServiceSelection.objects.filter(
                    submission=submission
                ).exclude(service_id__in=service_ids).delete()
                
                # Add new selections
                for service_id in service_ids:
                    service = get_object_or_404(Service, id=service_id, is_active=True)
                    CustomerServiceSelection.objects.get_or_create(
                        submission=submission,
                        service=service
                    )

                clear_bundle_if_invalid(submission, save=True)
                
                return Response({'message': 'Services added successfully'})
        
        except Exception as e:
            return Response({'error': str(e)}, status=status.HTTP_400_BAD_REQUEST)


class RemoveServiceFromSubmissionView(APIView):
    """Remove a single service from a customer submission."""
    permission_classes = [AllowAny]

    def delete(self, request, submission_id, service_id):
        submission = get_object_or_404(CustomerSubmission, id=submission_id)

        # Once approved, the quote is treated as finalized.
        if submission.status == "approved":
            return Response(
                {"error": "Cannot remove services from an approved submission."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        selection = get_object_or_404(
            CustomerServiceSelection,
            submission=submission,
            service_id=service_id,
        )

        try:
            with transaction.atomic():
                # Cascades will remove question responses and package quotes.
                selection.delete()

                # Recompute whether the submission is fully completed.
                submit_responses_view = SubmitServiceResponsesView()
                all_services_completed = submit_responses_view._check_all_services_completed_optimized(submission)
                submission.status = "submitted" if all_services_completed else "draft"

                # Recompute surcharge flags (quote totals already include surcharges in package totals).
                submission.quote_surcharge_applicable = submission.customerserviceselection_set.filter(
                    surcharge_applicable=True
                ).exists()
                if not submission.quote_surcharge_applicable:
                    submission.total_surcharges = Decimal("0.00")

                submission.save()

                # Recalculate totals after service removal.
                submit_final_view = SubmitFinalQuoteView()
                submit_final_view._calculate_final_totals_new(submission)

            # Sync GHL contact tags to match new status (draft -> "quote drafted", submitted -> "quote_requested").
            if not submission.is_on_the_go:
                sync_ghl_contact_tags_for_submission_status(submission)

            # Return updated submission payload for convenience.
            refreshed = get_object_or_404(CustomerSubmission, id=submission_id)
            return Response(
                {
                    "message": "Service removed successfully",
                    "all_services_completed": all_services_completed,
                    "submission": CustomerSubmissionDetailSerializer(refreshed, context={"request": request}).data,
                },
                status=status.HTTP_200_OK,
            )
        except Exception as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)

# Step 4: Get questions for a specific service
class ServiceQuestionsView(APIView):
    """Get questions for a specific service"""
    permission_classes = [AllowAny]
    
    def get(self, request, service_id):
        service = get_object_or_404(Service, id=service_id, is_active=True)
        
        # Get root questions (no parent)
        root_questions = Question.objects.filter(
            service=service,
            is_active=True,
            parent_question__isnull=True
        ).prefetch_related(
            'options',
            'sub_questions',
            'child_questions__options',
            'child_questions__sub_questions'
        ).order_by('order')
        
        serializer = QuestionPublicSerializer(root_questions, many=True, context={'request': request})
        
        return Response({
            'service': {
                'id': service.id,
                'name': service.name,
                'description': service.description
            },
            'questions': serializer.data
        })

# Step 5: Get conditional questions
class ConditionalQuestionsView(APIView):
    """Get conditional questions based on parent answer"""
    permission_classes = [AllowAny]
    
    def post(self, request):
        serializer = ConditionalQuestionRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        
        parent_question_id = serializer.validated_data['parent_question_id']
        answer = serializer.validated_data.get('answer')
        option_id = serializer.validated_data.get('option_id')
        
        parent_question = get_object_or_404(Question, id=parent_question_id)
        
        # Build filter for conditional questions
        filter_kwargs = {
            'parent_question': parent_question,
            'is_active': True
        }
        
        if answer:
            filter_kwargs['condition_answer'] = answer
        if option_id:
            filter_kwargs['condition_option_id'] = option_id
        
        conditional_questions = Question.objects.filter(**filter_kwargs).prefetch_related(
            'options',
            'sub_questions'
        ).order_by('order')
        
        questions_serializer = QuestionPublicSerializer(conditional_questions, many=True, context={'request': request})
        
        return Response({
            'parent_question_id': parent_question_id,
            'conditional_questions': questions_serializer.data
        })

# Step 6: Submit service responses and calculate pricing
class SubmitServiceResponsesView(APIView):
    """Submit responses for a service including conditional questions"""
    permission_classes = [AllowAny]
    
    def post(self, request, submission_id, service_id):
        """Submit service responses including measurement questions"""
        self.bid_in_person=False
        
        # Debug: Log the request
        print(f"[DEBUG] ========== SubmitServiceResponsesView.post START ==========")
        print(f"[DEBUG] submission_id: {submission_id}, service_id: {service_id}")
        print(f"[DEBUG] Request method: {request.method}")
        print(f"[DEBUG] Request data type: {type(request.data)}")
        print(f"[DEBUG] Request data: {request.data}")
        
        try:
            # Optimize: Prefetch related objects to avoid N+1 queries
            print(f"[DEBUG] Step 1: Fetching submission...")
            submission = get_object_or_404(
                CustomerSubmission.objects.select_related('location', 'size_range'),
                id=submission_id
            )
            print(f"[DEBUG] Step 1: Submission found - {submission.id}")
            
            print(f"[DEBUG] Step 2: Fetching service selection...")
            service_selection = get_object_or_404(
                CustomerServiceSelection.objects.select_related('service', 'service__settings'), 
                submission=submission,
                service_id=service_id
            )
            print(f"[DEBUG] Step 2: Service selection found - {service_selection.id}")
            
            responses = request.data.get('responses', [])
            print(f"[DEBUG] Step 3: Responses count: {len(responses)}")
            print(f"[DEBUG] Step 3: Responses data: {responses}")
            
            with transaction.atomic():
                print(f"[DEBUG] Step 4: Starting transaction...")
                
                # Validate conditional question logic first
                print(f"[DEBUG] Step 5: Validating conditional responses...")
                validation_result = self._validate_conditional_responses(responses, service_id)
                print(f"[DEBUG] Step 5: Validation result: {validation_result}")
                if not validation_result['valid']:
                    print(f"[DEBUG] Step 5: Validation failed, returning error")
                    return Response({
                        'error': 'Invalid conditional question responses',
                        'details': validation_result['errors']
                    }, status=status.HTTP_400_BAD_REQUEST)
                
                # Clear existing responses
                print(f"[DEBUG] Step 6: Clearing existing responses...")
                deleted_count = service_selection.question_responses.all().delete()[0]
                print(f"[DEBUG] Step 6: Deleted {deleted_count} existing responses")
                
                # Process responses in dependency order (parents first, then children)
                print(f"[DEBUG] Step 7: Ordering responses by dependency...")
                ordered_responses = self._order_responses_by_dependency(responses)
                print(f"[DEBUG] Step 7: Ordered responses count: {len(ordered_responses)}")
                
                # OPTIMIZATION: Prefetch all packages and related data once
                print(f"[DEBUG] Step 8: Fetching packages...")
                packages = Package.objects.filter(service=service_selection.service, is_active=True).select_related('service')
                print(f"[DEBUG] Step 8: Found {packages.count()} packages")
                
                # OPTIMIZATION: Prefetch all sqft mappings for all packages at once
                print(f"[DEBUG] Step 9: Fetching sqft mappings...")
                sqft_mappings = {}
                if submission.size_range:
                    sqft_mappings = {
                        mapping.service_package_id: mapping.price
                        for mapping in ServicePackageSizeMapping.objects.filter(
                            service_package__in=packages,
                            global_size=submission.size_range
                        ).select_related('service_package', 'global_size')
                    }
                print(f"[DEBUG] Step 9: Found {len(sqft_mappings)} sqft mappings")
                
                # OPTIMIZATION: Prefetch all questions at once to avoid N+1 queries
                print(f"[DEBUG] Step 10: Fetching questions...")
                question_ids = [r['question_id'] for r in ordered_responses]
                print(f"[DEBUG] Step 10: Question IDs: {question_ids}")
                questions_dict = {
                    q.id: q for q in Question.objects.filter(id__in=question_ids).select_related('service')
                }
                print(f"[DEBUG] Step 10: Found {len(questions_dict)} questions")
                
                total_adjustment = Decimal('0.00')
                print(f"[DEBUG] Step 11: Processing {len(ordered_responses)} responses...")
                
                for idx, response_data in enumerate(ordered_responses):
                    print(f"[DEBUG] Step 11.{idx+1}: Processing response {idx+1}/{len(ordered_responses)}")
                    print(f"[DEBUG] Step 11.{idx+1}: Response data: {response_data}")
                    
                    question_id = response_data['question_id']
                    question_type = response_data.get('question_type', 'unknown')
                    print(f"[DEBUG] Step 11.{idx+1}: Question ID: {question_id}, Type: {question_type}")
                    
                    question = questions_dict.get(question_id)
                    if not question:
                        print(f"[DEBUG] Step 11.{idx+1}: Question not in dict, fetching...")
                        question = get_object_or_404(Question, id=question_id)
                    print(f"[DEBUG] Step 11.{idx+1}: Question found: {question.question_text[:50]}")
                    
                    # Create question response
                    print(f"[DEBUG] Step 11.{idx+1}: Creating CustomerQuestionResponse...")
                    question_response = CustomerQuestionResponse.objects.create(
                        service_selection=service_selection,
                        question=question,
                        yes_no_answer=response_data.get('yes_no_answer'),
                        text_answer=response_data.get('text_answer', '')
                    )
                    print(f"[DEBUG] Step 11.{idx+1}: QuestionResponse created: {question_response.id}")
                    
                    # Process response data and store related objects
                    print(f"[DEBUG] Step 11.{idx+1}: Processing question response data...")
                    self._process_question_response_data(question, response_data, question_response)
                    print(f"[DEBUG] Step 11.{idx+1}: Question response data processed")
                    
                    # Calculate pricing adjustment (for averaging only) - optimized
                    print(f"[DEBUG] Step 11.{idx+1}: Calculating question adjustment...")
                    question_adjustment = self._calculate_question_adjustment_for_averaging(
                        question, response_data, question_response, service_selection
                    )
                    print(f"[DEBUG] Step 11.{idx+1}: Question adjustment: {question_adjustment}")
                    
                    question_response.price_adjustment = question_adjustment
                    question_response.save()
                    print(f"[DEBUG] Step 11.{idx+1}: QuestionResponse saved with adjustment")
                    
                    total_adjustment += question_adjustment
                    print(f"[DEBUG] Step 11.{idx+1}: Total adjustment so far: {total_adjustment}")
                
                # Update service selection totals (this is just for averaging display)
                print(f"[DEBUG] Step 12: Updating service selection totals...")
                service_selection.question_adjustments = total_adjustment
                service_selection.save()
                print(f"[DEBUG] Step 12: Service selection updated, total_adjustment: {total_adjustment}")
                
                surcharge_for_submission = False
                # Generate package quotes for ALL packages - optimized
                print(f"[DEBUG] Step 13: Generating package quotes...")
                surcharge_applied, surcharge_price = self._generate_all_package_quotes_optimized(
                    service_selection, submission, packages, sqft_mappings
                )
                
                print(f"[DEBUG] Step 13: Package quotes generated")
                print(f"[DEBUG] Step 13: surcharge_applied: {surcharge_applied}, surcharge_price: {surcharge_price}")
                if surcharge_applied:
                    surcharge_for_submission = True
                    print(f"[DEBUG] Step 13: Surcharge will be applied to submission")

                # After all services processed
                print(f"[DEBUG] Step 14: Checking if all services completed...")
                # Check if all services have responses - optimized
                all_services_completed = self._check_all_services_completed_optimized(submission)
                print(f"[DEBUG] Step 14: All services completed: {all_services_completed}")
                
                if all_services_completed:
                    print(f"[DEBUG] Step 14: Setting submission status to 'submitted'")
                    submission.status = 'submitted'
                    submission.save()
                    
                if surcharge_for_submission:
                    print(f"[DEBUG] Step 15: Applying surcharge to submission...")
                    submission.quote_surcharge_applicable = True
                    submission.total_surcharges = surcharge_price
                    print(f"[DEBUG] Step 15: Surcharge applied: {surcharge_price}")
                
                print(f"[DEBUG] Step 16: Setting bid_in_person flag...")
                submission.is_bid_in_person = self.bid_in_person
                submission.save()
                print(f"[DEBUG] Step 16: Submission saved, bid_in_person: {self.bid_in_person}")
                print(f"[DEBUG] Step 16: submission.total_surcharges: {submission.total_surcharges}")

                if not submission.is_on_the_go:
                    print(f"[DEBUG] Step 17: Creating/updating GHL contact...")
                    create_or_update_ghl_contact(submission)
                    print(f"[DEBUG] Step 17: GHL contact processed")
                else:
                    print(f"[DEBUG] Step 17: Skipping GHL contact (on_the_go)")
                
                print(f"[DEBUG] Step 18: Preparing success response...")
                response_data = {
                    'message': 'Responses submitted successfully',
                    'all_services_completed': all_services_completed,
                    'total_questions_answered': len(ordered_responses),
                    'conditional_questions_answered': len([r for r in responses if r.get('parent_question_id')])
                }
                print(f"[DEBUG] Step 18: Response data: {response_data}")
                print(f"[DEBUG] ========== SubmitServiceResponsesView.post SUCCESS - Returning response ==========")
                return Response(response_data)
        
        except Exception as e:
            import traceback
            print(f"[DEBUG] ========== SubmitServiceResponsesView.post EXCEPTION ==========")
            print(f"[DEBUG] Exception type: {type(e).__name__}")
            print(f"[DEBUG] Exception message: {str(e)}")
            print(f"[DEBUG] Exception traceback:")
            traceback.print_exc()
            print(f"[DEBUG] ========== END EXCEPTION ==========")
            return Response({'error': str(e)}, status=status.HTTP_400_BAD_REQUEST)
    
    def _process_question_response_data(self, question, response_data, question_response):
        """Process and store response data for different question types"""
        print(f"[DEBUG] _process_question_response_data: Question type: {question.question_type}")
        print(f"[DEBUG] _process_question_response_data: Response data keys: {response_data.keys()}")
        
        if question.question_type in ['describe', 'quantity']:
            print(f"[DEBUG] _process_question_response_data: Processing {question.question_type} question")
            selected_options = response_data.get('selected_options', [])
            print(f"[DEBUG] _process_question_response_data: Selected options count: {len(selected_options)}")
            
            # Use set to prevent duplicates
            processed_options = set()
            
            for idx, option_data in enumerate(selected_options):
                print(f"[DEBUG] _process_question_response_data: Processing option {idx+1}/{len(selected_options)}")
                option_id = option_data['option_id']
                quantity = option_data.get('quantity', 1)
                
                # Create unique key to prevent duplicates
                option_key = f"{option_id}_{quantity}"
                if option_key in processed_options:
                    print(f"[DEBUG] _process_question_response_data: Skipping duplicate option: {option_key}")
                    continue
                processed_options.add(option_key)
                
                option = get_object_or_404(QuestionOption, id=option_id)
                print(f"[DEBUG] _process_question_response_data: Creating CustomerOptionResponse for option: {option.option_text}")
                
                CustomerOptionResponse.objects.create(
                    question_response=question_response,
                    option=option,
                    quantity=quantity
                )
                print(f"[DEBUG] _process_question_response_data: CustomerOptionResponse created")
        
        elif question.question_type == 'measurement':
            print(f"[DEBUG] _process_question_response_data: Processing MEASUREMENT question")
            measurements = response_data.get('measurements', [])
            print(f"[DEBUG] _process_question_response_data: Measurements array: {measurements}")
            print(f"[DEBUG] _process_question_response_data: Measurements count: {len(measurements)}")
            
            for idx, measurement_data in enumerate(measurements):
                print(f"[DEBUG] _process_question_response_data: Processing measurement {idx+1}/{len(measurements)}")
                print(f"[DEBUG] _process_question_response_data: Measurement data: {measurement_data}")
                
                option_id = measurement_data.get('option_id')
                length = Decimal(str(measurement_data.get('length', 0)))
                width = Decimal(str(measurement_data.get('width', 0)))
                quantity = measurement_data.get('quantity', 1)
                
                print(f"[DEBUG] _process_question_response_data: Parsed values - option_id: {option_id}, length: {length}, width: {width}, quantity: {quantity}")
                
                if option_id and length > 0 and width > 0:
                    print(f"[DEBUG] _process_question_response_data: Valid measurement, fetching option...")
                    option = get_object_or_404(QuestionOption, id=option_id)
                    print(f"[DEBUG] _process_question_response_data: Option found: {option.option_text}")
                    
                    print(f"[DEBUG] _process_question_response_data: Creating CustomerMeasurementResponse...")
                    measurement_response = CustomerMeasurementResponse.objects.create(
                        question_response=question_response,
                        option=option,
                        length=length,
                        width=width,
                        quantity=quantity
                    )
                    print(f"[DEBUG] _process_question_response_data: CustomerMeasurementResponse created with ID: {measurement_response.id}")
                else:
                    print(f"[DEBUG] _process_question_response_data: Invalid measurement data - skipping")
                    print(f"[DEBUG] _process_question_response_data: option_id: {option_id}, length: {length}, width: {width}")
            
            print(f"[DEBUG] _process_question_response_data: Finished processing all measurements")
        
        elif question.question_type == 'multiple_yes_no':
            sub_question_answers = response_data.get('sub_question_answers', [])
            
            # Use set to prevent duplicates
            processed_sub_questions = set()
            
            for sub_answer in sub_question_answers:
                answer = sub_answer.get('answer')
                if answer is not True and answer is not False:
                    continue
                sub_question_id = sub_answer['sub_question_id']
                
                if sub_question_id in processed_sub_questions:
                    continue
                processed_sub_questions.add(sub_question_id)
                
                sub_question = get_object_or_404(SubQuestion, id=sub_question_id)
                
                CustomerSubQuestionResponse.objects.create(
                    question_response=question_response,
                    sub_question=sub_question,
                    answer=answer
                )
    
    def _calculate_question_adjustment_for_averaging(self, question, response_data, question_response, service_selection):
        """Calculate average adjustment across packages (for display only)"""
        packages = Package.objects.filter(service=question.service, is_active=True)
        if not packages.exists():
            return Decimal('0.00')
        
        total_adjustment = Decimal('0.00')
        package_count = 0
        
        for package in packages:
            # Get package-specific sqft price
            base_sqft_price = self._get_package_sqft_price(service_selection.submission, package)
            
            # Calculate adjustment for this package
            package_adjustment = self._calculate_single_package_adjustment(
                question, response_data, question_response, package, base_sqft_price
            )
            total_adjustment += package_adjustment
            package_count += 1
        
        return total_adjustment / package_count if package_count > 0 else Decimal('0.00')
    
    def _calculate_question_adjustment_for_averaging_optimized(self, question, response_data, question_response, service_selection, packages, sqft_mappings):
        """Calculate average adjustment across packages (for display only) - OPTIMIZED"""
        if not packages.exists():
            return Decimal('0.00')
        
        total_adjustment = Decimal('0.00')
        package_count = 0
        
        # Prefetch all pricing data for this question across all packages
        question_pricings = {
            qp.package_id: qp 
            for qp in QuestionPricing.objects.filter(
                question=question, 
                package__in=packages
            ).select_related('package', 'question')
        }
        
        for package in packages:
            # Get package-specific sqft price from pre-fetched dict
            package_sqft_price = sqft_mappings.get(package.id, Decimal('0.00'))
            
            # Get pricing from pre-fetched dict
            pricing = question_pricings.get(package.id)
            
            package_adjustment = self._calculate_single_package_adjustment_optimized(
                question, response_data, question_response, package, package_sqft_price, pricing
            )
            total_adjustment += package_adjustment
            package_count += 1
        
        return total_adjustment / package_count if package_count > 0 else Decimal('0.00')
    
    def _get_package_sqft_price(self, submission, package):
        """Get the package-specific square footage price"""
        if not submission.size_range:
            return Decimal('0.00')
            
        sqft_mapping = ServicePackageSizeMapping.objects.filter(
            service_package=package,
            global_size=submission.size_range
        ).first()

        print("sqft_mapping.price: ", sqft_mapping.price)
        
        return sqft_mapping.price if sqft_mapping else Decimal('0.00')
    
    def _calculate_single_package_adjustment(self, question, response_data, question_response, package, base_sqft_price):
        """Calculate adjustment for a single package"""
        package_adjustment = Decimal('0.00')
        
        if question.question_type == 'yes_no':
            if response_data.get('yes_no_answer') is True:
                pricing = QuestionPricing.objects.filter(
                    question=question, package=package
                ).first()
                if pricing and pricing.yes_pricing_type not in ['ignore', 'fixed_price']:
                    package_adjustment = self._apply_pricing_rule(
                        pricing.yes_pricing_type, pricing.yes_value,
                        pricing.value_type, base_sqft_price
                    )
        
        elif question.question_type in ['describe', 'quantity']:
            # Use stored responses to prevent duplication
            package_adjustment = self._calculate_options_question_adjustment_from_stored(
                question_response, package, base_sqft_price
            )
        
        elif question.question_type == 'multiple_yes_no':
            # Use stored responses to prevent duplication
            package_adjustment = self._calculate_sub_questions_adjustment_from_stored(
                question_response, package, base_sqft_price
            )
        
        elif question.question_type == 'measurement':
            # Use stored responses to prevent duplication
            package_adjustment = self._calculate_measurement_question_adjustment(
                question_response, package
            )
        
        elif question.question_type == 'conditional':
            # Handle conditional questions (same as yes_no for now)
            if response_data.get('yes_no_answer') is True:
                pricing = QuestionPricing.objects.filter(
                    question=question, package=package
                ).first()
                if pricing and pricing.yes_pricing_type not in ['ignore', 'fixed_price']:
                    package_adjustment = self._apply_pricing_rule(
                        pricing.yes_pricing_type, pricing.yes_value,
                        pricing.value_type, base_sqft_price
                    )
        
        return package_adjustment
    
    def _calculate_single_package_adjustment_optimized(self, question, response_data, question_response, package, base_sqft_price, pricing=None):
        """Calculate adjustment for a single package - OPTIMIZED"""
        package_adjustment = Decimal('0.00')
        
        if question.question_type == 'yes_no':
            if response_data.get('yes_no_answer') is True:
                if pricing and pricing.yes_pricing_type not in ['ignore', 'fixed_price']:
                    package_adjustment = self._apply_pricing_rule(
                        pricing.yes_pricing_type, pricing.yes_value,
                        pricing.value_type, base_sqft_price
                    )
        
        elif question.question_type in ['describe', 'quantity']:
            # Use stored responses to prevent duplication
            package_adjustment = self._calculate_options_question_adjustment_from_stored(
                question_response, package, base_sqft_price
            )
        
        elif question.question_type == 'multiple_yes_no':
            # Use stored responses to prevent duplication
            package_adjustment = self._calculate_sub_questions_adjustment_from_stored(
                question_response, package, base_sqft_price
            )
        
        elif question.question_type == 'measurement':
            # Use stored responses to prevent duplication
            package_adjustment = self._calculate_measurement_question_adjustment(
                question_response, package
            )
        
        elif question.question_type == 'conditional':
            # Handle conditional questions (same as yes_no for now)
            if response_data.get('yes_no_answer') is True:
                if pricing and pricing.yes_pricing_type not in ['ignore', 'fixed_price']:
                    package_adjustment = self._apply_pricing_rule(
                        pricing.yes_pricing_type, pricing.yes_value,
                        pricing.value_type, base_sqft_price
                    )
        
        return package_adjustment
    
    def _calculate_options_question_adjustment_from_stored(self, question_response, package, base_sqft_price):
        """Calculate adjustment for options question using stored responses (prevents duplication)"""
        total_adjustment = Decimal('0.00')
        total_quantity = 0
        
        # Calculate base adjustments and total quantity from stored responses
        option_adjustments = {}
        for option_response in question_response.option_responses.all():
            option = option_response.option
            quantity = option_response.quantity
            total_quantity += quantity
            
            # Get pricing for this option and package
            pricing = OptionPricing.objects.filter(
                option=option,
                package=package
            ).first()
            
            if pricing and pricing.pricing_type not in ['ignore', 'fixed_price']:
                base_adjustment = self._apply_pricing_rule(
                    pricing.pricing_type, pricing.value,
                    pricing.value_type, base_sqft_price, quantity
                )
                option_adjustments[str(option.id)] = {
                    'base_adjustment': base_adjustment,
                    'quantity': quantity,
                    'option': option
                }
                total_adjustment += base_adjustment
            elif pricing and pricing.pricing_type in ['fixed_price']:
                print("reached herererreeerererererereerererrrrrrrr122")
                self.bid_in_person=True
        
        # Apply quantity discounts if this is a quantity question
        if question_response.question.question_type == 'quantity':
            total_adjustment = self._apply_quantity_discounts(
                question_response.question, option_adjustments, total_quantity, total_adjustment
            )
        
        return total_adjustment
    
    def _calculate_options_question_adjustment_from_stored_optimized(self, question_response, package, base_sqft_price, all_option_pricings):
        """Calculate adjustment for options question using stored responses (prevents duplication) - OPTIMIZED"""
        total_adjustment = Decimal('0.00')
        total_quantity = 0
        
        # Calculate base adjustments and total quantity from stored responses
        option_adjustments = {}
        for option_response in question_response.option_responses.all():
            option = option_response.option
            quantity = option_response.quantity
            total_quantity += quantity
            
            pricing = all_option_pricings.get((option.id, package.id))
            
            if pricing and pricing.pricing_type not in ['ignore', 'fixed_price']:
                base_adjustment = self._apply_pricing_rule(
                    pricing.pricing_type, pricing.value,
                    pricing.value_type, base_sqft_price, quantity
                )
                option_adjustments[str(option.id)] = {
                    'base_adjustment': base_adjustment,
                    'quantity': quantity,
                    'option': option
                }
                total_adjustment += base_adjustment
            elif pricing and pricing.pricing_type in ['fixed_price']:
                print("reached herererreeerererererereerererrrrrrrr122")
                self.bid_in_person=True
        
        
        # Apply quantity discounts if this is a quantity question
        if question_response.question.question_type == 'quantity':
            total_adjustment = self._apply_quantity_discounts(
                question_response.question, option_adjustments, total_quantity, total_adjustment
            )
        
        return total_adjustment
    
    def _calculate_sub_questions_adjustment_from_stored(self, question_response, package, base_sqft_price):
        """Calculate adjustment for multiple yes/no questions using stored responses"""
        total_adjustment = Decimal('0.00')
        
        print(f"[DEBUG] Processing sub-questions from stored responses with base_sqft_price={base_sqft_price}")
        
        for sub_response in question_response.sub_question_responses.all():
            if sub_response.answer:  # Only process True answers
                sub_question = sub_response.sub_question
                
                # Get pricing for this sub-question and package
                pricing = SubQuestionPricing.objects.filter(
                    sub_question=sub_question,
                    package=package
                ).first()
                
                if pricing and pricing.yes_pricing_type not in ['ignore', 'fixed_price']:
                    adjustment = self._apply_pricing_rule(
                        pricing.yes_pricing_type, 
                        pricing.yes_value,
                        pricing.value_type, 
                        base_sqft_price
                    )
                    print(f"[DEBUG] Sub-question {sub_question.id} adjustment: {adjustment}")
                    total_adjustment += adjustment
                elif pricing and pricing.yes_pricing_type in ['fixed_price']:
                    print("reached herererreeerererererereerererrrrrrrr122")
                    self.bid_in_person=True
                    print(f"[DEBUG] Sub-question {sub_question.id} pricing ignored or not found")
        
        print(f"[DEBUG] Total sub-questions adjustment: {total_adjustment}")
        return total_adjustment
    
    def _calculate_sub_questions_adjustment_from_stored_optimized(self, question_response, package, base_sqft_price, all_sub_question_pricings):
        """Calculate adjustment for multiple yes/no questions using stored responses - OPTIMIZED"""
        total_adjustment = Decimal('0.00')
        
        print(f"[DEBUG] Processing sub-questions from stored responses with base_sqft_price={base_sqft_price}")
        
        for sub_response in question_response.sub_question_responses.all():
            if sub_response.answer:  # Only process True answers
                sub_question = sub_response.sub_question
                
                # Get pricing from pre-fetched dict
                pricing = all_sub_question_pricings.get((sub_question.id, package.id))
                
                if pricing and pricing.yes_pricing_type not in ['ignore', 'fixed_price']:
                    adjustment = self._apply_pricing_rule(
                        pricing.yes_pricing_type, 
                        pricing.yes_value,
                        pricing.value_type, 
                        base_sqft_price
                    )
                    print(f"[DEBUG] Sub-question {sub_question.id} adjustment: {adjustment}")
                    total_adjustment += adjustment
                elif pricing and pricing.yes_pricing_type in ['fixed_price']:
                    print("reached herererreeerererererereerererrrrrrrr122")
                    self.bid_in_person=True
                    print(f"[DEBUG] Sub-question {sub_question.id} pricing ignored or not found")
        
        print(f"[DEBUG] Total sub-questions adjustment: {total_adjustment}")
        return total_adjustment
    
    def _calculate_measurement_question_adjustment(self, question_response, package):
        """Calculate total price for measurement question using stored responses
        
        Returns the total price calculated from measurements (length × width × quantity × price_per_unit).
        This total can replace the base_price if it's higher.
        """
        # Get pricing for this question and package
        pricing = QuestionPricing.objects.filter(
            question=question_response.question,
            package=package
        ).first()
        
        if not pricing:
            print(f"[DEBUG] _calculate_measurement_question_adjustment: No pricing found for question {question_response.question.id} and package {package.id}")
            return Decimal('0.00')
        
        # Skip if pricing type is 'ignore'
        if pricing.yes_pricing_type == 'ignore':
            print(f"[DEBUG] _calculate_measurement_question_adjustment: Pricing type is 'ignore', skipping calculation")
            return Decimal('0.00')
        
        # Get all measurement responses
        measurement_responses = question_response.measurement_responses.all()
        if not measurement_responses.exists():
            print(f"[DEBUG] _calculate_measurement_question_adjustment: No measurement responses found for question {question_response.question.id}")
            return Decimal('0.00')
        
        print(f"[DEBUG] _calculate_measurement_question_adjustment: Found {measurement_responses.count()} measurement responses")
        print(f"[DEBUG] _calculate_measurement_question_adjustment: Pricing type: {pricing.yes_pricing_type}, Value type: {pricing.value_type}, Value: {pricing.yes_value}")
        
        total_price = Decimal('0.00')
        base_price = package.base_price
        
        # Calculate for each measurement row
        for measurement in measurement_responses:
            area = measurement.length * measurement.width
            quantity = Decimal(str(measurement.quantity))
            
            # Calculate price for this row based on value_type
            if pricing.value_type == 'percent':
                # Percentage: (area × quantity) × (base_price × yes_value / 100)
                if base_price > 0:
                    unit_price = base_price * (pricing.yes_value / Decimal('100'))
                    row_total = area * quantity * unit_price
                else:
                    row_total = Decimal('0.00')
            else:
                # Amount: (area × quantity) × yes_value (price per unit area)
                row_total = area * quantity * pricing.yes_value
            
            # For measurement questions, we typically use upcharge_percent as the pricing type
            # but treat it as a total price calculation, not an adjustment
            # Discounts are handled separately if needed
            if pricing.yes_pricing_type == 'discount_percent':
                # For discounts, we still calculate the total but it will be handled in adjustments
                # For now, we'll return 0 and let it be handled as an adjustment
                print(f"[DEBUG] _calculate_measurement_question_adjustment: Discount type not supported for measurement total, treating as 0")
                row_total = Decimal('0.00')
            
            total_price += row_total
            print(f"[DEBUG] _calculate_measurement_question_adjustment: Measurement row - length: {measurement.length}, width: {measurement.width}, qty: {quantity}, area: {area}, row_total: {row_total}")
        
        print(f"[DEBUG] _calculate_measurement_question_adjustment: Total price: {total_price}")
        return total_price
    
    def _apply_pricing_rule(self, pricing_type, value, value_type, base_sqft_price, quantity=1):
        """Apply pricing rule based on type and value type"""
        if pricing_type in ['ignore', 'fixed_price']:
            return Decimal('0.00')
        
        print(f"[DEBUG] Pricing calculation: type={pricing_type}, value={value}, value_type={value_type}, base_sqft_price={base_sqft_price}, quantity={quantity}")
        
        # Calculate base amount based on value_type
        if value_type == 'percent':
            if base_sqft_price == 0:
                print(f"[DEBUG] Warning: base_sqft_price is 0, percentage calculation will result in 0")
                base_amount = Decimal('0.00')
            else:
                base_amount = base_sqft_price * (Decimal(str(value)) / Decimal('100'))
                print(f"[DEBUG] Percentage calculation: {base_sqft_price} * ({value}/100) = {base_amount}")
        else:
            # Fixed amount
            base_amount = Decimal(str(value))
            print(f"[DEBUG] Fixed amount: {base_amount}")
        
        # Apply quantity multiplier for relevant pricing types
        if pricing_type == 'per_quantity':
            base_amount *= quantity
            print(f"[DEBUG] Applied per_quantity: {base_amount}")
        elif pricing_type in ['upcharge_percent', 'discount_percent', 'fixed_price'] and quantity > 1:
            # For quantity questions, multiply by quantity
            base_amount *= quantity
            print(f"[DEBUG] Applied quantity multiplier: {base_amount}")
        
        # Apply sign based on pricing type
        if pricing_type == 'discount_percent':
            result = -base_amount
            print(f"[DEBUG] Applied discount (negative): {result}")
            return result
        else:
            print(f"[DEBUG] Final result (positive): {base_amount}")
            return base_amount
    
    def _apply_quantity_discounts(self, question, option_adjustments, total_quantity, base_total):
        """Apply quantity discounts for quantity-type questions"""
        discounted_total = base_total
        
        # Get all quantity discounts for this question
        quantity_discounts = QuantityDiscount.objects.filter(
            question=question,
            min_quantity__lte=total_quantity
        ).order_by('-min_quantity')
        
        # Apply option-specific discounts
        for option_id, adjustment_data in option_adjustments.items():
            option_discounts = quantity_discounts.filter(
                option_id=option_id,
                scope='option'
            )
            
            if option_discounts.exists():
                discount = option_discounts.first()
                if discount.discount_type == 'percent':
                    discount_amount = adjustment_data['base_adjustment'] * (discount.value / 100)
                    discounted_total -= discount_amount
        
        # Apply whole-question discounts
        whole_question_discounts = quantity_discounts.filter(
            option__isnull=True,
            scope='question'
        )
        
        if whole_question_discounts.exists():
            discount = whole_question_discounts.first()
            if discount.discount_type == 'percent':
                discount_amount = base_total * (discount.value / 100)
                discounted_total -= discount_amount
        
        return discounted_total
    
    def _generate_all_package_quotes(self, service_selection, submission):
        """Generate quotes for ALL packages in the service with correct package-specific pricing"""
        service = service_selection.service
        packages = Package.objects.filter(service=service, is_active=True).select_related('service')
        
        # Prefetch sqft mappings
        sqft_mappings = {}
        if submission.size_range:
            sqft_mappings = {
                mapping.service_package_id: mapping.price
                for mapping in ServicePackageSizeMapping.objects.filter(
                    service_package__in=packages,
                    global_size=submission.size_range
                ).select_related('service_package', 'global_size')
            }
        
        return self._generate_all_package_quotes_optimized(service_selection, submission, packages, sqft_mappings)
    
    def _generate_all_package_quotes_optimized(self, service_selection, submission, packages, sqft_mappings):
        """Generate quotes for ALL packages in the service with correct package-specific pricing - OPTIMIZED"""
        service = service_selection.service
        
        surcharge_applied = False
        surcharge_amount_applied = Decimal('0.00')
        
        if submission.location and hasattr(service, 'settings'):
            try:
                settings = service.settings
                if settings.apply_trip_charge_to_bid:
                    surcharge_amount_applied = submission.location.trip_surcharge
                    service_selection.surcharge_applicable = True
                    service_selection.surcharge_amount = surcharge_amount_applied
                    surcharge_applied = True
                    service_selection.save()
            except ServiceSettings.DoesNotExist:
                pass
        
        # ✅ PRESERVE admin overrides before deleting quotes
        existing_quotes = service_selection.package_quotes.all()
        admin_overrides = {}
        for quote in existing_quotes:
            if quote.admin_override_price is not None:
                admin_overrides[quote.package_id] = {
                    'admin_override_price': quote.admin_override_price,
                    'admin_override_set_at': quote.admin_override_set_at,
                    'admin_override_set_by': quote.admin_override_set_by
                }
        
        # Clear existing quotes for this service
        service_selection.package_quotes.all().delete()
        
        # OPTIMIZATION: Prefetch all package features for all packages at once
        all_package_features = PackageFeature.objects.filter(
            package__in=packages
        ).select_related('package', 'feature')
        
        # Organize features by package
        features_by_package = {}
        for pf in all_package_features:
            package_id = pf.package_id
            if package_id not in features_by_package:
                features_by_package[package_id] = {'included': [], 'excluded': []}
            if pf.is_included:
                features_by_package[package_id]['included'].append(str(pf.feature.id))
            else:
                features_by_package[package_id]['excluded'].append(str(pf.feature.id))
        
        # OPTIMIZATION: Prefetch all question responses with related data at once
        question_responses = service_selection.question_responses.all().prefetch_related(
            'question',
            'option_responses__option',
            'sub_question_responses__sub_question',
            'measurement_responses__option'  # Prefetch measurement responses
        )
        
        # OPTIMIZATION: Prefetch all pricing rules for all packages and questions
        question_ids = [qr.question_id for qr in question_responses]
        all_question_pricings = {}
        if question_ids:
            all_question_pricings = {
                (qp.question_id, qp.package_id): qp
                for qp in QuestionPricing.objects.filter(
                    question_id__in=question_ids,
                    package__in=packages
                ).select_related('question', 'package')
            }
        
        all_option_pricings = {}
        all_sub_question_pricings = {}
        
        # Get all option IDs and sub-question IDs
        option_ids = []
        sub_question_ids = []
        for qr in question_responses:
            for opt_resp in qr.option_responses.all():
                option_ids.append(opt_resp.option_id)
            for sub_resp in qr.sub_question_responses.all():
                sub_question_ids.append(sub_resp.sub_question_id)
        
        if option_ids:
            all_option_pricings = {
                (op.option_id, op.package_id): op
                for op in OptionPricing.objects.filter(
                    option_id__in=option_ids,
                    package__in=packages
                ).select_related('option', 'package')
            }
        
        if sub_question_ids:
            all_sub_question_pricings = {
                (sqp.sub_question_id, sqp.package_id): sqp
                for sqp in SubQuestionPricing.objects.filter(
                    sub_question_id__in=sub_question_ids,
                    package__in=packages
                ).select_related('sub_question', 'package')
            }
        
        # All measurement-type questions (sum each; previously only the first was used)
        measurement_question_responses = [
            qr for qr in question_responses
            if qr.question.question_type == 'measurement'
        ]

        # Recurring price range (display only): same answers, with the service's
        # recurring overrides swapped in. Does not touch the quoted price below.
        recurring_responses = None
        recurring_settings = get_recurring_settings(service)
        if recurring_settings is not None:
            overrides = recurring_settings.recurring_answer_overrides or {}
            override_options = load_override_options(overrides, packages, all_option_pricings)
            recurring_responses = build_recurring_question_responses(
                question_responses, overrides, override_options
            )
        
        # Generate quotes for each package
        for package in packages:
            base_price = package.base_price
            
            # Get package-specific sqft price from pre-fetched dict
            sqft_price = sqft_mappings.get(package.id, Decimal('0.00'))
            
            # Sum measurement totals across every measurement question for this package
            measurement_total = Decimal('0.00')
            for mqr in measurement_question_responses:
                row_total = self._calculate_measurement_question_adjustment(mqr, package)
                measurement_total += row_total
            if measurement_question_responses:
                print(f"[DEBUG] Measurement questions ({len(measurement_question_responses)}) for package {package.name} - measurement_total: {measurement_total}, base_price: {base_price}")
            
            # Calculate OTHER question adjustments (excluding measurement questions)
            # Filter out measurement questions from adjustments calculation
            other_question_responses = [
                qr for qr in question_responses 
                if qr.question.question_type != 'measurement'
            ]
            
            question_adjustments = self._calculate_package_specific_adjustments_new_optimized(
                other_question_responses, package, sqft_price, 
                all_question_pricings, all_option_pricings, all_sub_question_pricings
            )
            
            # Measurement logic: effective_base = max(measurement_total, base_price)
            # measurement_total should always be positive (it's a total price, not an adjustment)
            if measurement_total > 0:
                effective_base_price = max(measurement_total, base_price)
                print(f"[DEBUG] Measurement override for package {package.name} - base_price: {base_price}, measurement_total: {measurement_total}, effective_base: {effective_base_price}")
            else:
                effective_base_price = base_price
            
            # Calculate total: effective_base + sqft + other_adjustments + surcharge
            # If measurement exists and is higher than base, use measurement_total
            # Otherwise use normal logic
            if measurement_total > 0:
                # Measurement question exists: effective_base + sqft + other_adjustments + surcharge
                quoted_total = effective_base_price + sqft_price + question_adjustments + surcharge_amount_applied
                total_price = quoted_total
            else:
                # Normal logic: quoted_total = sqft + adjustments + surcharge
                # If below base_price, use base_price
                quoted_total = sqft_price + question_adjustments + surcharge_amount_applied
                total_price = base_price if quoted_total < base_price else quoted_total
            
            print(f"[DEBUG] Package {package.name} - base: {base_price}, measurement: {measurement_total}, effective_base: {effective_base_price}, sqft: {sqft_price}, adjustments: {question_adjustments}, surcharge: {surcharge_amount_applied}, total: {total_price}")

            recurring_base_price = None
            if recurring_responses is not None:
                recurring_base_price = self._calculate_recurring_base_price(
                    recurring_responses, package, base_price, sqft_price,
                    surcharge_amount_applied, all_question_pricings,
                    all_option_pricings, all_sub_question_pricings,
                )
            
            # Get package features from pre-fetched dict
            package_features_data = features_by_package.get(package.id, {'included': [], 'excluded': []})
            included_features = package_features_data['included']
            excluded_features = package_features_data['excluded']
            
            # Create the quote
            quote = CustomerPackageQuote.objects.create(
                service_selection=service_selection,
                package=package,
                base_price=base_price,  # Original base price
                sqft_price=sqft_price,
                question_adjustments=question_adjustments,  # Other adjustments (non-measurement)
                measurement_total=measurement_total,  # Measurement calculation total
                surcharge_amount=surcharge_amount_applied,  # Store actual surcharge amount
                total_price=total_price,
                recurring_base_price=recurring_base_price,
                included_features=included_features,
                excluded_features=excluded_features,
                is_selected=False
            )
            
            # ✅ RESTORE admin override if it existed for this package
            if package.id in admin_overrides:
                override_data = admin_overrides[package.id]
                quote.admin_override_price = override_data['admin_override_price']
                quote.admin_override_set_at = override_data['admin_override_set_at']
                quote.admin_override_set_by = override_data['admin_override_set_by']
                quote.save()
        
        return surcharge_applied, surcharge_amount_applied
    
    def _calculate_recurring_base_price(self, recurring_responses, package, base_price, sqft_price,
                                        surcharge_amount, all_question_pricings,
                                        all_option_pricings, all_sub_question_pricings):
        """Package price using the recurring answers. Same formula as the quoted price."""
        # The pricing helpers may flag bid-in-person; that must follow the real answers only.
        saved_bid_in_person = getattr(self, 'bid_in_person', False)
        try:
            measurement_total = Decimal('0.00')
            for qr in recurring_responses:
                if qr.question.question_type == 'measurement':
                    measurement_total += self._calculate_measurement_question_adjustment(qr, package)

            adjustments = self._calculate_package_specific_adjustments_new_optimized(
                [qr for qr in recurring_responses if qr.question.question_type != 'measurement'],
                package, sqft_price,
                all_question_pricings, all_option_pricings, all_sub_question_pricings
            )
        finally:
            self.bid_in_person = saved_bid_in_person

        if measurement_total > 0:
            return max(measurement_total, base_price) + sqft_price + adjustments + surcharge_amount
        quoted_total = sqft_price + adjustments + surcharge_amount
        return base_price if quoted_total < base_price else quoted_total

    def _calculate_package_specific_adjustments_new(self, service_selection, package, base_sqft_price):
        """Calculate question adjustments specific to a package with package-specific sqft pricing"""
        # Fallback to optimized version with prefetching
        question_responses = service_selection.question_responses.all().prefetch_related(
            'question',
            'option_responses__option',
            'sub_question_responses__sub_question'
        )
        
        # Prefetch pricing data
        question_ids = [qr.question_id for qr in question_responses]
        all_question_pricings = {}
        if question_ids:
            all_question_pricings = {
                (qp.question_id, qp.package_id): qp
                for qp in QuestionPricing.objects.filter(
                    question_id__in=question_ids,
                    package=package
                ).select_related('question', 'package')
            }
        
        option_ids = []
        sub_question_ids = []
        for qr in question_responses:
            for opt_resp in qr.option_responses.all():
                option_ids.append(opt_resp.option_id)
            for sub_resp in qr.sub_question_responses.all():
                sub_question_ids.append(sub_resp.sub_question_id)
        
        all_option_pricings = {}
        if option_ids:
            all_option_pricings = {
                (op.option_id, op.package_id): op
                for op in OptionPricing.objects.filter(
                    option_id__in=option_ids,
                    package=package
                ).select_related('option', 'package')
            }
        
        all_sub_question_pricings = {}
        if sub_question_ids:
            all_sub_question_pricings = {
                (sqp.sub_question_id, sqp.package_id): sqp
                for sqp in SubQuestionPricing.objects.filter(
                    sub_question_id__in=sub_question_ids,
                    package=package
                ).select_related('sub_question', 'package')
            }
        
        return self._calculate_package_specific_adjustments_new_optimized(
            question_responses, package, base_sqft_price,
            all_question_pricings, all_option_pricings, all_sub_question_pricings
        )
    
    def _calculate_package_specific_adjustments_new_optimized(self, question_responses, package, base_sqft_price, 
                                                               all_question_pricings, all_option_pricings, all_sub_question_pricings):
        """Calculate question adjustments specific to a package with package-specific sqft pricing - OPTIMIZED"""
        total_adjustment = Decimal('0.00')
        
        print(f"[DEBUG] Calculating adjustments for package {package.id} ({package.name}) with package_sqft_price={base_sqft_price}")
        
        for question_response in question_responses:
            question = question_response.question
            
            # Skip measurement questions - they are handled separately
            if question.question_type == 'measurement':
                print(f"[DEBUG] Skipping measurement question {question.id} in adjustments calculation")
                continue
            
            if question.question_type == 'yes_no':
                if question_response.yes_no_answer is True:
                    pricing = all_question_pricings.get((question.id, package.id))
                    if pricing and pricing.yes_pricing_type not in ['ignore', 'fixed_price']:
                        adjustment = self._apply_pricing_rule(
                            pricing.yes_pricing_type, pricing.yes_value,
                            pricing.value_type, base_sqft_price
                        )
                        print(f"[DEBUG] Yes/No question {question.id} adjustment for package {package.id}: {adjustment}")
                        total_adjustment += adjustment
                    elif pricing and pricing.yes_pricing_type in ['fixed_price']:
                        print("reached herererreeerererererereerererrrrrrrr")
                        self.bid_in_person=True
                        
            
            elif question.question_type in ['describe', 'quantity']:
                adjustment = self._calculate_options_question_adjustment_from_stored_optimized(
                    question_response, package, base_sqft_price, all_option_pricings
                )
                print(f"[DEBUG] Options question {question.id} adjustment for package {package.id}: {adjustment}")
                total_adjustment += adjustment
            
            elif question.question_type == 'multiple_yes_no':
                adjustment = self._calculate_sub_questions_adjustment_from_stored_optimized(
                    question_response, package, base_sqft_price, all_sub_question_pricings
                )
                print(f"[DEBUG] Multi yes/no question {question.id} adjustment for package {package.id}: {adjustment}")
                total_adjustment += adjustment
            
            elif question.question_type == 'conditional':
                if question_response.yes_no_answer is True:
                    pricing = all_question_pricings.get((question.id, package.id))
                    if pricing and pricing.yes_pricing_type not in ['ignore', 'fixed_price']:
                        adjustment = self._apply_pricing_rule(
                            pricing.yes_pricing_type, pricing.yes_value,
                            pricing.value_type, base_sqft_price
                        )
                        print(f"[DEBUG] Conditional question {question.id} adjustment for package {package.id}: {adjustment}")
                        total_adjustment += adjustment

                    elif pricing and pricing.yes_pricing_type in ['fixed_price']:
                        print("reached herererreeerererererereerererrrrrrrr122")
                        self.bid_in_person=True
        
        print(f"[DEBUG] Total adjustment for package {package.id} ({package.name}): {total_adjustment}")
        return total_adjustment

    # Keep all other methods unchanged...
    def _validate_conditional_responses(self, responses, service_id):
        """Validate that conditional questions are only answered when conditions are met"""
        validation_errors = []
        
        # Create lookup maps
        responses_by_question = {r['question_id']: r for r in responses}
        
        for response in responses:
            question_id = response['question_id']
            
            # Skip validation for non-conditional questions
            if not response.get('parent_question_id'):
                continue
                
            try:
                question = Question.objects.get(id=question_id)
                parent_question_id = response['parent_question_id']
                
                # Check if parent question was answered
                if parent_question_id not in responses_by_question:
                    validation_errors.append(
                        f"Conditional question {question_id} answered but parent {parent_question_id} not found"
                    )
                    continue
                
                parent_response = responses_by_question[parent_question_id]
                parent_question = Question.objects.get(id=parent_question_id)
                
                # Validate condition based on type
                condition_met = self._check_condition_met(
                    parent_question, parent_response, question, response
                )
                
                if not condition_met:
                    validation_errors.append(
                        f"Conditional question {question_id} answered but condition not met"
                    )
                    
            except Question.DoesNotExist:
                validation_errors.append(f"Question {question_id} not found")
        
        return {
            'valid': len(validation_errors) == 0,
            'errors': validation_errors
        }
    
    def _check_condition_met(self, parent_question, parent_response, conditional_question, conditional_response):
        """Check if the condition for a conditional question is met"""
        
        # For yes/no parent questions
        if parent_question.question_type == 'yes_no':
            expected_answer = conditional_question.condition_answer
            actual_answer = 'yes' if parent_response.get('yes_no_answer') else 'no'
            return expected_answer == actual_answer
        
        # For option-based parent questions (describe/quantity)
        elif parent_question.question_type in ['describe', 'quantity']:
            expected_option_id = str(conditional_question.condition_option_id) if conditional_question.condition_option_id else None
            selected_options = parent_response.get('selected_options', [])
            selected_option_ids = [str(opt['option_id']) for opt in selected_options]
            
            return expected_option_id in selected_option_ids
        
        # For multiple_yes_no parent questions
        elif parent_question.question_type == 'multiple_yes_no':
            sub_answers = parent_response.get('sub_question_answers', [])
            return any(sub['answer'] for sub in sub_answers)
        
        return False
    
    def _order_responses_by_dependency(self, responses):
        """Order responses so parent questions are processed before conditional questions"""
        parent_responses = []
        conditional_responses = []
        
        for response in responses:
            if response.get('parent_question_id'):
                conditional_responses.append(response)
            else:
                parent_responses.append(response)
        
        # Sort conditional responses by their parent order
        conditional_responses.sort(key=lambda x: x.get('parent_question_id', ''))
        
        return parent_responses + conditional_responses

    def _check_all_services_completed(self, submission):
        """Check if all selected services have responses"""
        return self._check_all_services_completed_optimized(submission)
    
    def _check_all_services_completed_optimized(self, submission):
        """Check if all selected services have responses - OPTIMIZED"""
        service_selections = submission.customerserviceselection_set.all().prefetch_related(
            'question_responses__question',
            'service'
        )
        
        # OPTIMIZATION: Prefetch all root questions for all services at once
        service_ids = [ss.service_id for ss in service_selections]
        all_root_questions = Question.objects.filter(
            service_id__in=service_ids,
            is_active=True,
            parent_question__isnull=True
        ).select_related('service')
        
        # Organize questions by service
        root_questions_by_service = {}
        for q in all_root_questions:
            service_id = q.service_id
            if service_id not in root_questions_by_service:
                root_questions_by_service[service_id] = []
            root_questions_by_service[service_id].append(q)
        
        # OPTIMIZATION: Prefetch all conditional questions at once
        root_question_ids = [q.id for q in all_root_questions]
        all_conditional_questions = Question.objects.filter(
            parent_question_id__in=root_question_ids,
            is_active=True
        ).select_related('parent_question', 'service')
        
        # Organize conditional questions by parent
        conditional_questions_by_parent = {}
        for q in all_conditional_questions:
            parent_id = q.parent_question_id
            if parent_id not in conditional_questions_by_parent:
                conditional_questions_by_parent[parent_id] = []
            conditional_questions_by_parent[parent_id].append(q)
        
        for selection in service_selections:
            # Get root questions for this service from pre-fetched dict
            root_questions = root_questions_by_service.get(selection.service_id, [])
            
            # If service has no questions, it's automatically considered complete
            if not root_questions:
                continue
            
            # If service has questions but no responses, it's not complete
            if not selection.question_responses.exists():
                return False
            
            # Check if all root questions have responses
            answered_question_ids = set(
                selection.question_responses.values_list('question_id', flat=True)
            )
            
            for root_question in root_questions:
                if root_question.id not in answered_question_ids:
                    return False
                
                # Get conditional questions from pre-fetched dict
                conditional_questions = conditional_questions_by_parent.get(root_question.id, [])
                
                for conditional_question in conditional_questions:
                    # Check if condition is met
                    root_response = selection.question_responses.filter(
                        question=root_question
                    ).first()
                    
                    if self._should_conditional_question_be_answered(
                        conditional_question, root_response
                    ):
                        if conditional_question.id not in answered_question_ids:
                            return False
        
        return True

    def _should_conditional_question_be_answered(self, conditional_question, parent_response):
        """Check if a conditional question should be answered based on parent response"""
        if not parent_response:
            return False
        
        parent_question = conditional_question.parent_question
        
        # For yes/no parent questions
        if parent_question.question_type == 'yes_no':
            expected_answer = conditional_question.condition_answer
            actual_answer = 'yes' if parent_response.yes_no_answer else 'no'
            return expected_answer == actual_answer
        
        # For option-based parent questions
        elif parent_question.question_type in ['describe', 'quantity']:
            if conditional_question.condition_option:
                selected_options = parent_response.option_responses.all()
                selected_option_ids = [opt.option.id for opt in selected_options]
                return conditional_question.condition_option.id in selected_option_ids
        
        # For multiple_yes_no parent questions
        elif parent_question.question_type == 'multiple_yes_no':
            sub_responses = parent_response.sub_question_responses.all()
            return any(sub.answer for sub in sub_responses)
        
        return False
    


    

class SubmissionDetailView(generics.RetrieveUpdateAPIView):
    """Get detailed submission with all quotes"""
    queryset = CustomerSubmission.objects.all()
    serializer_class = CustomerSubmissionDetailSerializer
    permission_classes = [AllowAny]
    lookup_field = 'id'
    
    def get_object(self):
        submission_id = self.kwargs['id']
        return get_object_or_404(
            CustomerSubmission.objects.select_related(
                'location', 'applied_coupon', 'applied_bundle',
            ).prefetch_related(
                'applied_bundle__services',
                'customerserviceselection_set__service',
                'customerserviceselection_set__package_quotes__package',
                'customerserviceselection_set__question_responses__question',
                'customerserviceselection_set__question_responses__option_responses__option',
                'customerserviceselection_set__question_responses__sub_question_responses__sub_question',
                'customerserviceselection_set__question_responses__measurement_responses__option'
            ),
            id=submission_id
        )


class UpdateSubmissionNotesView(APIView):
    """Endpoint for admins to add/update notes on a submission"""
    permission_classes = [IsAdminPermission]
    
    def patch(self, request, submission_id):
        """Update notes for a submission (admin only)"""
        submission = get_object_or_404(CustomerSubmission, id=submission_id)
        
        serializer = SubmissionNotesUpdateSerializer(
            submission, 
            data=request.data, 
            partial=True
        )
        
        if serializer.is_valid():
            serializer.save()
            return Response({
                'message': 'Notes updated successfully',
                'data': serializer.data
            }, status=status.HTTP_200_OK)
        
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class UpdateSubmissionSqftView(APIView):
    """
    Update submission size (size_range and/or actual_sqft) and recalculate package
    quotes for all services using the same logic as submit-responses.
    """
    permission_classes = [AllowAny]

    def patch(self, request, submission_id):
        print("submission_id: ", submission_id)
        submission = get_object_or_404(CustomerSubmission, id=submission_id)
        size_range_id = request.data.get("size_range")
        actual_sqft = request.data.get("actual_sqft")
        print("size_range_id: ", size_range_id)
        print("actual_sqft: ", actual_sqft)
        if size_range_id is None and actual_sqft is None:
            return Response(
                {"error": "Provide at least one of: size_range, actual_sqft"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if size_range_id is not None:
            size_range = get_object_or_404(GlobalSizePackage, id=size_range_id)
            submission.size_range = size_range
        if actual_sqft is not None:
            submission.actual_sqft = actual_sqft if actual_sqft != "" else None
        submission.save()

        submit_responses_view = SubmitServiceResponsesView()
        submit_final_view = SubmitFinalQuoteView()

        with transaction.atomic():
            for service_selection in submission.customerserviceselection_set.all().select_related("service"):
                previously_selected_package_id = service_selection.selected_package_id
                submit_responses_view._generate_all_package_quotes(service_selection, submission)
                if previously_selected_package_id:
                    new_quote = service_selection.package_quotes.filter(
                        package_id=previously_selected_package_id
                    ).first()
                    if new_quote:
                        service_selection.package_quotes.update(is_selected=False)
                        new_quote.is_selected = True
                        new_quote.save()
                        service_selection.final_base_price = new_quote.base_price + new_quote.sqft_price
                        service_selection.final_sqft_price = new_quote.sqft_price
                        service_selection.final_total_price = new_quote.total_price
                        service_selection.save()

            submit_final_view._calculate_final_totals_new(submission)

        return Response(
            {
                "message": "Sqft updated and package prices recalculated.",
                "submission_id": str(submission.id),
                "size_range": str(submission.size_range_id) if submission.size_range_id else None,
                "actual_sqft": submission.actual_sqft,
                "final_total": float(submission.final_total),
            },
            status=status.HTTP_200_OK,
        )


# Quote images (upload to GHL media, store URL in SubmissionImage)
class ListQuoteImagesView(APIView):
    """List images for a submission (quote)."""
    permission_classes = [AllowAny]

    def get(self, request, submission_id):
        submission = get_object_or_404(CustomerSubmission, id=submission_id)
        images = submission.images.all()
        serializer = SubmissionImageSerializer(images, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)


class UploadQuoteImageView(APIView):
    """Upload an image for a quote; file is stored in GHL media, URL saved in SubmissionImage."""
    permission_classes = [AllowAny]

    def post(self, request, submission_id):
        submission = get_object_or_404(CustomerSubmission, id=submission_id)
        uploaded_file = request.FILES.get("file")
        if not uploaded_file:
            return Response(
                {"error": "No file provided. Send multipart/form-data with key 'file'."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        from accounts.models import GHLAuthCredentials
        credentials = GHLAuthCredentials.objects.first()
        if not credentials or not credentials.location_id:
            return Response(
                {"error": "GHL credentials or location ID not configured."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        result = upload_file_to_ghl_media(uploaded_file, credentials.location_id)
        if not result:
            return Response(
                {"error": "Failed to upload file to media storage."},
                status=status.HTTP_502_BAD_GATEWAY,
            )
        image = SubmissionImage.objects.create(
            submission=submission,
            url=result.get("url", ""),
            file_id=result.get("fileId", ""),
            trace_id=result.get("traceId"),
        )
        serializer = SubmissionImageSerializer(image)
        return Response(serializer.data, status=status.HTTP_201_CREATED)


class DeleteQuoteImageView(APIView):
    """Delete a quote image: remove from GHL media and delete SubmissionImage."""
    permission_classes = [AllowAny]

    def delete(self, request, submission_id, image_id):
        submission = get_object_or_404(CustomerSubmission, id=submission_id)
        image = get_object_or_404(SubmissionImage, id=image_id, submission=submission)
        from accounts.models import GHLAuthCredentials
        credentials = GHLAuthCredentials.objects.first()
        location_id = credentials.location_id if credentials else None
        if location_id:
            delete_file_from_ghl_media(image.file_id, location_id)
        image.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


# Step 8: Submit final quote
class SubmitFinalQuoteView(APIView):
    """Submit the final quote with updated pricing logic including add-ons"""
    permission_classes = [AllowAny]
    
    def post(self, request, submission_id):
        submission = get_object_or_404(CustomerSubmission, id=submission_id)

        print("submission: ", submission.total_surcharges)
        
        # Check if packages are already selected (from Step 8)
        if submission.status == 'packages_selected':
            # Packages already selected, just need final confirmation
            serializer = SubmitFinalQuoteSerializer(data=request.data)
        elif submission.status == 'draft' or submission.status == 'submitted':
            # Need to select packages first, then submit
            serializer = SubmitFinalQuoteSerializer(data=request.data)
            # if not request.data.get('selected_packages'):
            #     return Response({
            #         'error': 'Please select packages first or use the package selection endpoint'
            #     }, status=status.HTTP_400_BAD_REQUEST)
        else:
            return Response({
                'error': f'Invalid submission status: {submission.status}. Complete all steps first.'
            }, status=status.HTTP_400_BAD_REQUEST)
        
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        
        try:
            with transaction.atomic():
                # If packages are provided in payload, update selections
                if serializer.validated_data.get('selected_packages'):
                    self._update_package_selections(submission, serializer.validated_data['selected_packages'])
                
                # Update submission with additional information
                submission.status = 'approved'
                
                # Store additional submission details
                additional_data = {
                    'additional_notes': serializer.validated_data.get('additional_notes', ''),
                    'preferred_contact_method': serializer.validated_data.get('preferred_contact_method', 'email'),
                    'preferred_start_date': (
                        serializer.validated_data.get('preferred_start_date').isoformat()
                        if serializer.validated_data.get('preferred_start_date') else None
                    ),                    
                    'marketing_consent': serializer.validated_data.get('marketing_consent', False),
                    'signature': serializer.validated_data.get('signature', ""),
                    'submitted_at': timezone.now().isoformat()
                }

                if not serializer.validated_data.get('coupon_id', ''):
                    submission.is_coupon_applied=False
                    submission.applied_coupon=None
                
                submission.additional_data = additional_data
                submission.save()
                
                # Calculate final totals with new logic (including add-ons)
                # if submission.final_total == Decimal('0.00'):
                self._calculate_final_totals_new(submission)
                    
                # Send notifications, create orders, etc.

                if not submission.is_on_the_go:
                    create_or_update_ghl_contact(submission, is_submit=True)
                
                return Response({
                    'message': 'Quote submitted successfully',
                    'submission_id': submission.id,
                    'final_total': submission.final_total,
                    'quote_url': f'/quote/{submission.id}/',
                    'status': submission.status,
                    'submitted_at': timezone.now().isoformat()
                })
        
        except ValueError as exc:
            return Response({'error': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        except Exception as e:
            return Response({'error': str(e)}, status=status.HTTP_400_BAD_REQUEST)
    
    def _update_package_selections(self, submission, selected_packages):
        """Update package selections if provided in payload"""
        sync_package_selections(submission, selected_packages, recalculate=False)
    
    def _calculate_final_totals_new(self, submission):
        """Calculate final totals for the submission (services → bundle → add-ons → coupon)."""
        recalculate_submission_totals(submission, debug=True)
    
    def _get_package_sqft_price(self, submission, package):
        """Get the package-specific square footage price"""
        if not submission.size_range:
            return Decimal('0.00')
            
        sqft_mapping = ServicePackageSizeMapping.objects.filter(
            service_package=package,
            global_size=submission.size_range
        ).first()

        print(f"[DEBUG] sqft_mapping.price for package {package.id}: {sqft_mapping.price if sqft_mapping else 'None'}")
        
        return sqft_mapping.price if sqft_mapping else Decimal('0.00')
    



class EditServiceResponsesView(APIView):
    """Edit responses for a submitted service while preserving package selection"""
    permission_classes = [AllowAny]  # Or your custom permission
    
    # Add this property to reuse in helper methods
    bid_in_person = False
    
    def put(self, request, submission_id, service_id):
        """
        Edit service responses after submission.
        Preserves package selection and recalculates all totals.
        """
        self.bid_in_person = False  # Reset for each request
        
        submission = get_object_or_404(CustomerSubmission, id=submission_id)
        
        # Allow editing for both 'submitted' and 'approved' statuses
        if submission.status not in ['submitted', 'approved']:
            return Response({
                'error': 'Can only edit responses for submitted or approved quotes'
            }, status=status.HTTP_400_BAD_REQUEST)
        
        service_selection = get_object_or_404(
            CustomerServiceSelection,
            submission=submission,
            service_id=service_id
        )
        
        # Capture current state for history
        old_package_quote = service_selection.package_quotes.filter(is_selected=True).first()
        old_total = submission.final_total
        old_responses_snapshot = self._capture_responses_snapshot(service_selection)
        
        responses_present = 'responses' in request.data
        responses = request.data.get('responses', [])
        edited_by = request.data.get('edited_by', 'admin')
        edit_reason = request.data.get('edit_reason', '')
        
        try:
            with transaction.atomic():
                # Package-only edit path: switch package and preserve existing responses
                new_package_id = request.data.get('new_package_id')
                is_package_only = bool(new_package_id) and (not responses_present or not responses)
                if is_package_only:
                    # Regenerate quotes based on existing stored responses
                    surcharge_applied, surcharge_price = self._generate_all_package_quotes(
                        service_selection, submission
                    )

                    # Switch the selected package
                    self._restore_package_selection(
                        service_selection,
                        new_package_id,
                        submission
                    )

                    if surcharge_applied:
                        submission.quote_surcharge_applicable = True
                        submission.total_surcharges = surcharge_price

                    submission.is_bid_in_person = self.bid_in_person

                    # Recalculate totals
                    self._recalculate_final_totals_after_edit(submission)

                    # Track edit
                    submission.last_edited_at = timezone.now()
                    submission.edited_by = edited_by
                    submission.edit_count += 1
                    submission.save()

                    new_package_quote = service_selection.package_quotes.filter(is_selected=True).first()
                    return Response({
                        'message': 'Package switched successfully (responses preserved)',
                        'submission_id': submission.id,
                        'service_id': service_id,
                        'selected_package': {
                        'id': new_package_quote.package.id,
                        'name': new_package_quote.package.name,
                        'new_price': new_package_quote.effective_total_price
                        } if new_package_quote else None,
                        'final_total': submission.final_total
                    })

                # Validate conditional question logic for full edits
                validation_result = self._validate_conditional_responses(responses, service_id)
                if not validation_result['valid']:
                    return Response({
                        'error': 'Invalid conditional question responses',
                        'details': validation_result['errors']
                    }, status=status.HTTP_400_BAD_REQUEST)
                
                # IMPORTANT: Save the currently selected package before clearing responses
                previously_selected_package = service_selection.selected_package
                previously_selected_package_id = previously_selected_package.id if previously_selected_package else None
                
                # Clear existing responses (but not the service selection itself)
                service_selection.question_responses.all().delete()
                
                # Process new responses
                ordered_responses = self._order_responses_by_dependency(responses)
                total_adjustment = Decimal('0.00')
                
                for response_data in ordered_responses:
                    question_id = response_data['question_id']
                    question = get_object_or_404(Question, id=question_id)
                    
                    # Create question response
                    question_response = CustomerQuestionResponse.objects.create(
                        service_selection=service_selection,
                        question=question,
                        yes_no_answer=response_data.get('yes_no_answer'),
                        text_answer=response_data.get('text_answer', '')
                    )
                    
                    # Process response data
                    self._process_question_response_data(question, response_data, question_response)
                    
                    # Calculate adjustment
                    question_adjustment = self._calculate_question_adjustment_for_averaging(
                        question, response_data, question_response, service_selection
                    )
                    
                    question_response.price_adjustment = question_adjustment
                    question_response.save()
                    
                    total_adjustment += question_adjustment
                
                # Update service selection adjustments
                service_selection.question_adjustments = total_adjustment
                service_selection.save()
                
                # Regenerate ALL package quotes with new pricing
                surcharge_applied, surcharge_price = self._generate_all_package_quotes(
                    service_selection, submission
                )
                
                # CRITICAL: Optionally switch package if admin provided new_package_id; else restore previous selection
                new_package_id = request.data.get('new_package_id')
                if new_package_id:
                    self._restore_package_selection(
                        service_selection,
                        new_package_id,
                        submission
                    )
                elif previously_selected_package_id:
                    self._restore_package_selection(
                        service_selection, 
                        previously_selected_package_id,
                        submission
                    )
                
                # Refresh service selection from database to get latest package quotes
                service_selection.refresh_from_db()
                
                # Update submission-level surcharge if applicable
                if surcharge_applied:
                    submission.quote_surcharge_applicable = True
                    submission.total_surcharges = surcharge_price
                
                submission.is_bid_in_person = self.bid_in_person
                
                # ALWAYS recalculate final totals after edit
                self._recalculate_final_totals_after_edit(submission)
                
                # Update edit tracking
                submission.last_edited_at = timezone.now()
                submission.edited_by = edited_by
                submission.edit_count += 1
                
                # Add to edit history
                edit_history_entry = {
                    'edited_at': timezone.now().isoformat(),
                    'edited_by': edited_by,
                    'service_id': str(service_id),
                    'service_name': service_selection.service.name,
                    'edit_reason': edit_reason,
                    'old_total': str(old_total),
                    'new_total': str(submission.final_total),
                    'old_question_adjustments': str(old_responses_snapshot.get('question_adjustments', '0.00')),
                    'new_question_adjustments': str(service_selection.question_adjustments),
                    'changes_summary': self._generate_changes_summary(old_responses_snapshot, responses)
                }
                
                if not submission.edit_history:
                    submission.edit_history = []
                submission.edit_history.append(edit_history_entry)
                
                # Check if all services are completed after edit and update status accordingly
                # Only update status if it was 'submitted' or 'approved' before editing
                if submission.status in ['submitted', 'approved']:
                    all_services_completed = self._check_all_services_completed_optimized(submission)
                    if all_services_completed:
                        # If it was 'approved', keep it as 'approved', otherwise set to 'submitted'
                        if submission.status != 'approved':
                            submission.status = 'submitted'
                    else:
                        # If not all services completed, set back to 'draft'
                        submission.status = 'draft'
                
                submission.save()

                # Sync GHL contact tags (and custom fields when submitted/approved) to match submission status
                if not submission.is_on_the_go:
                    if submission.status == "approved":
                        create_or_update_ghl_contact(submission, is_submit=True)
                    elif submission.status == "submitted":
                        create_or_update_ghl_contact(submission, is_submit=False)
                    else:
                        sync_ghl_contact_tags_for_submission_status(submission)

                # Get updated quote for response
                new_package_quote = service_selection.package_quotes.filter(is_selected=True).first()
                
                return Response({
                    'message': 'Responses updated successfully',
                    'submission_id': submission.id,
                    'service_id': service_id,
                    'total_questions_answered': len(ordered_responses),
                    'old_total': old_total,
                    'new_total': submission.final_total,
                    'total_change': submission.final_total - old_total,
                    'package_preserved': previously_selected_package_id is not None,
                    'selected_package': {
                        'id': new_package_quote.package.id,
                        'name': new_package_quote.package.name,
                        'old_price': old_package_quote.effective_total_price if old_package_quote else None,
                        'new_price': new_package_quote.effective_total_price
                    } if new_package_quote else None,
                    'edit_count': submission.edit_count,
                    'surcharge_applied': surcharge_applied
                })
        
        except Exception as e:
            return Response({'error': str(e)}, status=status.HTTP_400_BAD_REQUEST)
    
    def _restore_package_selection(self, service_selection, package_id, submission):
        """Restore the previously selected package and update service selection totals"""
        try:
            package_quote = CustomerPackageQuote.objects.get(
                service_selection=service_selection,
                package_id=package_id
            )
            
            service_selection.package_quotes.update(is_selected=False)
            package_quote.is_selected = True
            package_quote.save()
            
            service_selection.selected_package_id = package_id
            service_selection.final_base_price = package_quote.base_price + package_quote.sqft_price
            service_selection.final_sqft_price = package_quote.sqft_price
            service_selection.final_total_price = package_quote.effective_total_price
            service_selection.save()
            
            print(f"[DEBUG] Restored package selection: {package_id} with new price: {package_quote.effective_total_price}")
            
        except CustomerPackageQuote.DoesNotExist:
            print(f"[ERROR] Could not restore package {package_id} - quote not found after regeneration")
            service_selection.selected_package = None
            service_selection.save()
    
    def _recalculate_final_totals_after_edit(self, submission):
        """Recalculate final totals after editing responses."""
        submission.refresh_from_db()
        print(f"[DEBUG] Recalculating totals after edit for submission {submission.id}")
        recalculate_submission_totals(submission, debug=True)
        if submission.edit_count == 0 and not submission.original_final_total:
            submission.original_final_total = submission.final_total
            submission.save(update_fields=['original_final_total', 'updated_at'])
    
    def _check_all_services_completed_optimized(self, submission):
        """Check if all selected services have responses - OPTIMIZED"""
        from quote_app.models import Question
        
        service_selections = submission.customerserviceselection_set.all().prefetch_related(
            'question_responses__question',
            'service'
        )
        
        # OPTIMIZATION: Prefetch all root questions for all services at once
        service_ids = [ss.service_id for ss in service_selections]
        all_root_questions = Question.objects.filter(
            service_id__in=service_ids,
            is_active=True,
            parent_question__isnull=True
        ).select_related('service')
        
        # Organize questions by service
        root_questions_by_service = {}
        for q in all_root_questions:
            service_id = q.service_id
            if service_id not in root_questions_by_service:
                root_questions_by_service[service_id] = []
            root_questions_by_service[service_id].append(q)
        
        # OPTIMIZATION: Prefetch all conditional questions at once
        root_question_ids = [q.id for q in all_root_questions]
        all_conditional_questions = Question.objects.filter(
            parent_question_id__in=root_question_ids,
            is_active=True
        ).select_related('parent_question', 'service')
        
        # Organize conditional questions by parent
        conditional_questions_by_parent = {}
        for q in all_conditional_questions:
            parent_id = q.parent_question_id
            if parent_id not in conditional_questions_by_parent:
                conditional_questions_by_parent[parent_id] = []
            conditional_questions_by_parent[parent_id].append(q)
        
        for selection in service_selections:
            # Get root questions for this service from pre-fetched dict
            root_questions = root_questions_by_service.get(selection.service_id, [])
            
            # If service has no questions, it's automatically considered complete
            if not root_questions:
                continue
            
            # If service has questions but no responses, it's not complete
            if not selection.question_responses.exists():
                return False
            
            # Check if all root questions have responses
            answered_question_ids = set(
                selection.question_responses.values_list('question_id', flat=True)
            )
            
            for root_question in root_questions:
                if root_question.id not in answered_question_ids:
                    return False
                
                # Get conditional questions from pre-fetched dict
                conditional_questions = conditional_questions_by_parent.get(root_question.id, [])
                
                for conditional_question in conditional_questions:
                    # Check if condition is met
                    root_response = selection.question_responses.filter(
                        question=root_question
                    ).first()
                    
                    if self._should_conditional_question_be_answered(
                        conditional_question, root_response
                    ):
                        if conditional_question.id not in answered_question_ids:
                            return False
        
        return True

    def _should_conditional_question_be_answered(self, conditional_question, parent_response):
        """Check if a conditional question should be answered based on parent response"""
        if not parent_response:
            return False
        
        parent_question = conditional_question.parent_question
        
        # For yes/no parent questions
        if parent_question.question_type == 'yes_no':
            expected_answer = conditional_question.condition_answer
            actual_answer = 'yes' if parent_response.yes_no_answer else 'no'
            return expected_answer == actual_answer
        
        # For option-based parent questions
        elif parent_question.question_type in ['describe', 'quantity']:
            if conditional_question.condition_option:
                selected_options = parent_response.option_responses.all()
                selected_option_ids = [opt.option.id for opt in selected_options]
                return conditional_question.condition_option.id in selected_option_ids
        
        # For multiple_yes_no parent questions
        elif parent_question.question_type == 'multiple_yes_no':
            sub_responses = parent_response.sub_question_responses.all()
            return any(sub.answer for sub in sub_responses)
        
        return False
    
    def _capture_responses_snapshot(self, service_selection):
        """Capture current state of responses for history tracking"""
        snapshot = {
            'question_adjustments': service_selection.question_adjustments,
            'responses': []
        }
        
        for qr in service_selection.question_responses.all().prefetch_related(
            'option_responses__option',
            'sub_question_responses__sub_question',
            'measurement_responses__option'
        ):
            response_data = {
                'question_id': str(qr.question.id),
                'question_text': qr.question.question_text,
                'question_type': qr.question.question_type,
                'yes_no_answer': qr.yes_no_answer,
                'text_answer': qr.text_answer,
            }
            
            # Add option responses for describe/quantity questions
            if qr.question.question_type in ['describe', 'quantity']:
                response_data['selected_options'] = [
                    {
                        'option_id': str(opt_resp.option.id),
                        'quantity': opt_resp.quantity
                    }
                    for opt_resp in qr.option_responses.all()
                ]
            
            # Add sub-question responses for multiple_yes_no questions
            if qr.question.question_type == 'multiple_yes_no':
                response_data['sub_question_answers'] = [
                    {
                        'sub_question_id': str(sub_resp.sub_question.id),
                        'answer': sub_resp.answer
                    }
                    for sub_resp in qr.sub_question_responses.all()
                ]
            
            # Include measurement responses for measurement questions
            if qr.question.question_type == 'measurement':
                response_data['measurements'] = [
                    {
                        'option_id': str(meas_resp.option.id),
                        'length': float(meas_resp.length),
                        'width': float(meas_resp.width),
                        'quantity': meas_resp.quantity
                    }
                    for meas_resp in qr.measurement_responses.all()
                ]
            
            snapshot['responses'].append(response_data)
        
        return snapshot
    
    def _generate_changes_summary(self, old_snapshot, new_responses):
        """Generate a human-readable summary of what changed"""
        changes = []
        
        old_responses_dict = {r['question_id']: r for r in old_snapshot.get('responses', [])}
        new_responses_dict = {r['question_id']: r for r in new_responses}
        
        for qid, new_resp in new_responses_dict.items():
            if qid in old_responses_dict:
                old_resp = old_responses_dict[qid]
                question_type = new_resp.get('question_type', old_resp.get('question_type'))
                
                if question_type == 'yes_no':
                    if old_resp.get('yes_no_answer') != new_resp.get('yes_no_answer'):
                        changes.append(f"Question {qid}: answer changed")
                
                elif question_type in ['describe', 'quantity']:
                    old_options = set(
                        (opt['option_id'], opt.get('quantity', 1)) 
                        for opt in old_resp.get('selected_options', [])
                    )
                    new_options = set(
                        (opt['option_id'], opt.get('quantity', 1)) 
                        for opt in new_resp.get('selected_options', [])
                    )
                    if old_options != new_options:
                        changes.append(f"Question {qid}: options changed")
                
                elif question_type == 'multiple_yes_no':
                    old_subs = set(
                        (sub['sub_question_id'], sub['answer']) 
                        for sub in old_resp.get('sub_question_answers', [])
                    )
                    new_subs = set(
                        (sub['sub_question_id'], sub['answer']) 
                        for sub in new_resp.get('sub_question_answers', [])
                    )
                    if old_subs != new_subs:
                        changes.append(f"Question {qid}: sub-question answers changed")
                
                elif question_type == 'measurement':
                    old_measurements = [
                        (m['option_id'], m['length'], m['width'], m.get('quantity', 1))
                        for m in old_resp.get('measurements', [])
                    ]
                    new_measurements = [
                        (m['option_id'], m['length'], m['width'], m.get('quantity', 1))
                        for m in new_resp.get('measurements', [])
                    ]
                    if old_measurements != new_measurements:
                        changes.append(f"Question {qid}: measurements changed")
            else:
                changes.append(f"Question {qid}: new response added")
        
        for qid in old_responses_dict:
            if qid not in new_responses_dict:
                changes.append(f"Question {qid}: response removed")
        
        return changes if changes else ["No significant changes detected"]
    
    # ============ REUSE METHODS FROM SubmitServiceResponsesView ============
    # Import all necessary helper methods
    
    def _validate_conditional_responses(self, responses, service_id):
        """Reuse from SubmitServiceResponsesView"""
        return SubmitServiceResponsesView._validate_conditional_responses(self, responses, service_id)
    
    def _check_condition_met(self, parent_question, parent_response, conditional_question, conditional_response):
        """Reuse from SubmitServiceResponsesView"""
        return SubmitServiceResponsesView._check_condition_met(
            self, parent_question, parent_response, conditional_question, conditional_response
        )
    
    def _order_responses_by_dependency(self, responses):
        """Reuse from SubmitServiceResponsesView"""
        return SubmitServiceResponsesView._order_responses_by_dependency(self, responses)
    
    def _process_question_response_data(self, question, response_data, question_response):
        """Reuse from SubmitServiceResponsesView"""
        return SubmitServiceResponsesView._process_question_response_data(
            self, question, response_data, question_response
        )
    
    def _calculate_question_adjustment_for_averaging(self, question, response_data, question_response, service_selection):
        """Reuse from SubmitServiceResponsesView"""
        return SubmitServiceResponsesView._calculate_question_adjustment_for_averaging(
            self, question, response_data, question_response, service_selection
        )
    
    def _calculate_question_adjustment_for_averaging_optimized(self, question, response_data, question_response, service_selection, packages, sqft_mappings):
        """Reuse from SubmitServiceResponsesView"""
        return SubmitServiceResponsesView._calculate_question_adjustment_for_averaging_optimized(
            self, question, response_data, question_response, service_selection, packages, sqft_mappings
        )
    
    def _calculate_single_package_adjustment_optimized(self, question, response_data, question_response, package, base_sqft_price, pricing=None):
        """Reuse from SubmitServiceResponsesView"""
        return SubmitServiceResponsesView._calculate_single_package_adjustment_optimized(
            self, question, response_data, question_response, package, base_sqft_price, pricing
        )
    
    def _get_package_sqft_price(self, submission, package):
        """Reuse from SubmitServiceResponsesView"""
        return SubmitServiceResponsesView._get_package_sqft_price(self, submission, package)
    
    def _calculate_single_package_adjustment(self, question, response_data, question_response, package, base_sqft_price):
        """Reuse from SubmitServiceResponsesView"""
        return SubmitServiceResponsesView._calculate_single_package_adjustment(
            self, question, response_data, question_response, package, base_sqft_price
        )
    
    def _calculate_options_question_adjustment_from_stored(self, question_response, package, base_sqft_price):
        """Reuse from SubmitServiceResponsesView"""
        return SubmitServiceResponsesView._calculate_options_question_adjustment_from_stored(
            self, question_response, package, base_sqft_price
        )
    
    def _calculate_options_question_adjustment_from_stored_optimized(self, question_response, package, base_sqft_price, all_option_pricings):
        """Reuse from SubmitServiceResponsesView"""
        return SubmitServiceResponsesView._calculate_options_question_adjustment_from_stored_optimized(
            self, question_response, package, base_sqft_price, all_option_pricings
        )
    
    def _calculate_sub_questions_adjustment_from_stored(self, question_response, package, base_sqft_price):
        """Reuse from SubmitServiceResponsesView"""
        return SubmitServiceResponsesView._calculate_sub_questions_adjustment_from_stored(
            self, question_response, package, base_sqft_price
        )
    
    def _calculate_sub_questions_adjustment_from_stored_optimized(self, question_response, package, base_sqft_price, all_sub_question_pricings):
        """Reuse from SubmitServiceResponsesView"""
        return SubmitServiceResponsesView._calculate_sub_questions_adjustment_from_stored_optimized(
            self, question_response, package, base_sqft_price, all_sub_question_pricings
        )
    
    def _calculate_measurement_question_adjustment(self, question_response, package):
        """Reuse from SubmitServiceResponsesView"""
        return SubmitServiceResponsesView._calculate_measurement_question_adjustment(
            self, question_response, package
        )
    
    def _apply_pricing_rule(self, pricing_type, value, value_type, base_sqft_price, quantity=1):
        """Reuse from SubmitServiceResponsesView"""
        return SubmitServiceResponsesView._apply_pricing_rule(
            self, pricing_type, value, value_type, base_sqft_price, quantity
        )
    
    def _apply_quantity_discounts(self, question, option_adjustments, total_quantity, base_total):
        """Reuse from SubmitServiceResponsesView"""
        return SubmitServiceResponsesView._apply_quantity_discounts(
            self, question, option_adjustments, total_quantity, base_total
        )
    
    def _generate_all_package_quotes(self, service_selection, submission):
        """Reuse from SubmitServiceResponsesView"""
        return SubmitServiceResponsesView._generate_all_package_quotes(self, service_selection, submission)
    
    def _generate_all_package_quotes_optimized(self, service_selection, submission, packages, sqft_mappings):
        """Reuse from SubmitServiceResponsesView"""
        return SubmitServiceResponsesView._generate_all_package_quotes_optimized(
            self, service_selection, submission, packages, sqft_mappings
        )
    
    def _calculate_recurring_base_price(self, *args, **kwargs):
        """Reuse from SubmitServiceResponsesView"""
        return SubmitServiceResponsesView._calculate_recurring_base_price(self, *args, **kwargs)

    def _calculate_package_specific_adjustments_new(self, service_selection, package, base_sqft_price):
        """Reuse from SubmitServiceResponsesView"""
        return SubmitServiceResponsesView._calculate_package_specific_adjustments_new(
            self, service_selection, package, base_sqft_price
        )
    
    def _calculate_package_specific_adjustments_new_optimized(self, question_responses, package, base_sqft_price, 
                                                               all_question_pricings, all_option_pricings, all_sub_question_pricings):
        """Reuse from SubmitServiceResponsesView"""
        return SubmitServiceResponsesView._calculate_package_specific_adjustments_new_optimized(
            self, question_responses, package, base_sqft_price, 
            all_question_pricings, all_option_pricings, all_sub_question_pricings
        )
    



class CustomerAvailabilityView(APIView):
    """
    API endpoint to manage availability slots for a submission.
    Supports bulk creation (multiple dates/times in one request).
    """
    permission_classes=[AllowAny]
    def post(self, request, submission_id):
        """Add one or more availability options for a submission"""
        try:
            submission = CustomerSubmission.objects.get(id=submission_id)
        except CustomerSubmission.DoesNotExist:
            return Response({"error": "Submission not found."}, status=status.HTTP_404_NOT_FOUND)

        serializer = MultipleAvailabilitySerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        availabilities_data = serializer.validated_data["availabilities"]

        # Enforce max 2 total per submission
        existing_count = submission.availabilities.count()
        if existing_count + len(availabilities_data) > 2:
            return Response(
                {"error": f"You already have {existing_count} availability option(s). "
                          "You can only have a total of 2."},
                status=status.HTTP_400_BAD_REQUEST
            )

        created = []
        with transaction.atomic():
            for item in availabilities_data:
                date = item["date"]
                time = item["time"]

                # Avoid duplicate entries for same date/time
                if not CustomerAvailability.objects.filter(submission=submission, date=date, time=time).exists():
                    availability = CustomerAvailability.objects.create(
                        submission=submission, date=date, time=time
                    )
                    created.append(availability)

        response_serializer = CustomerAvailabilitySerializer(created, many=True)
        return Response(
            {"message": "Availabilities added successfully", "data": response_serializer.data},
            status=status.HTTP_201_CREATED,
        )

    def get(self, request, submission_id):
        """Fetch all availability options for a submission"""
        try:
            submission = CustomerSubmission.objects.get(id=submission_id)
        except CustomerSubmission.DoesNotExist:
            return Response({"error": "Submission not found."}, status=status.HTTP_404_NOT_FOUND)

        availabilities = submission.availabilities.all()
        serializer = CustomerAvailabilitySerializer(availabilities, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)



class SelectPackagesView(APIView):
    """Persist package selections before review / bundle / coupon steps."""
    permission_classes = [AllowAny]

    def post(self, request, submission_id):
        submission = get_object_or_404(CustomerSubmission, id=submission_id)

        if submission.status in ('approved', 'declined', 'expired'):
            return Response(
                {'error': f'Cannot select packages for a {submission.status} submission.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        selected_packages = request.data.get('selected_packages', [])
        if not selected_packages:
            return Response({'error': 'No packages selected'}, status=status.HTTP_400_BAD_REQUEST)

        try:
            with transaction.atomic():
                sync_package_selections(submission, selected_packages)
            submission.refresh_from_db()
            return Response({
                'message': 'Packages selected successfully',
                'submission_id': str(submission.id),
                'status': submission.status,
                'final_total': str(submission.final_total),
                'pricing_ready': submission_pricing_ready(submission),
            })
        except ValueError as exc:
            return Response({'error': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        except Exception as exc:
            return Response({'error': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        



# Utility views
class SubmissionStatusView(APIView):
    """Check submission status"""
    permission_classes = [AllowAny]
    
    def get(self, request, submission_id):
        submission = get_object_or_404(CustomerSubmission, id=submission_id)
        
        # Check if expired
        if submission.expires_at and submission.expires_at < timezone.now():
            submission.status = 'expired'
            submission.save()
        
        return Response({
            'id': submission.id,
            'status': submission.status,
            'expires_at': submission.expires_at,
            'created_at': submission.created_at
        })

class ServicePackagesView(APIView):
    """Get packages for a specific service"""
    permission_classes = [AllowAny]
    
    def get(self, request, service_id):
        service = get_object_or_404(Service, id=service_id, is_active=True)
        packages = Package.objects.filter(service=service, is_active=True).order_by('order')
        
        return Response({
            'service': ServicePublicSerializer(service).data,
            'packages': PackagePublicSerializer(packages, many=True).data
        })




class AddOnServiceListView(generics.ListAPIView):
    serializer_class = AddOnServiceSerializer
    permission_classes = [AllowAny]

    def get_queryset(self):
        from service_app.utils import filter_addons_for_services, get_submission_service_ids

        queryset = AddOnService.objects.prefetch_related('services').annotate(
            service_count=Count('services', distinct=True)
        )

        submission_id = self.request.query_params.get('submission_id')
        service_ids_param = self.request.query_params.get('service_ids')

        if submission_id:
            submission = get_object_or_404(CustomerSubmission, id=submission_id)
            service_ids = get_submission_service_ids(submission)
            return filter_addons_for_services(queryset, service_ids)

        if service_ids_param is not None:
            service_ids = [
                sid.strip() for sid in service_ids_param.split(',') if sid.strip()
            ]
            return filter_addons_for_services(queryset, service_ids)

        return queryset


# class AddAddOnsToSubmissionView(APIView):
#     permission_classes = [AllowAny]  # ✅ no auth

#     def post(self, request, submission_id):
#         addon_ids = request.data.get("addon_ids", [])
#         if not addon_ids:
#             return Response({"error": "addon_ids list is required"}, status=400)

#         try:
#             submission = get_object_or_404(CustomerSubmission, id=submission_id)
#             addons = AddOnService.objects.filter(id__in=addon_ids)
            
#             if not addons.exists():
#                 return Response({"error": "No valid add-ons found"}, status=400)

#             # Attach addons (many-to-many add)
#             submission.addons.add(*addons)

#             # ✅ Recalculate total_addons_price
#             total_price = submission.addons.aggregate(
#                 total=Sum("base_price")
#             )["total"] or Decimal("0.00")
#             submission.total_addons_price = total_price
#             submission.save()

#             return Response({
#                 "message": "Add-ons added successfully",
#                 "total_addons_price": str(submission.total_addons_price),
#                 "addons": AddOnServiceSerializer(submission.addons.all(), many=True).data
#             })
#         except Exception as e:
#             return Response({"error": str(e)}, status=400)
        
#     def delete(self, request, submission_id):
#         addon_ids = request.data.get("addon_ids", [])
#         if not addon_ids:
#             return Response({"error": "addon_ids list is required"}, status=400)

#         try:
#             submission = get_object_or_404(CustomerSubmission, id=submission_id)
#             addons = AddOnService.objects.filter(id__in=addon_ids)

#             if not addons.exists():
#                 return Response({"error": "No valid add-ons found"}, status=400)

#             # Remove addons (many-to-many remove)
#             submission.addons.remove(*addons)

#             # ✅ Recalculate total_addons_price
#             total_price = submission.addons.aggregate(
#                 total=Sum("base_price")
#             )["total"] or Decimal("0.00")
#             submission.total_addons_price = total_price
#             submission.save()

#             return Response({
#                 "message": "Add-ons removed successfully",
#                 "total_addons_price": str(submission.total_addons_price),
#                 "addons": AddOnServiceSerializer(submission.addons.all(), many=True).data
#             })
#         except Exception as e:
#             return Response({"error": str(e)}, status=400)
        

class AddAddOnsToSubmissionView(APIView):
    permission_classes = [AllowAny]

    def post(self, request, submission_id):
        """
        Add or update add-ons with quantity for a submission.
        Example payload:
        {
            "addons": [
                {"addon_id": "uuid1", "quantity": 2},
                {"addon_id": "uuid2", "quantity": 1}
            ]
        }
        """
        from service_app.utils import get_submission_service_ids

        addons_data = request.data.get("addons", [])
        if not addons_data:
            return Response({"error": "addons list is required"}, status=400)

        submission = get_object_or_404(CustomerSubmission, id=submission_id)
        service_ids = get_submission_service_ids(submission)

        for item in addons_data:
            addon_id = item.get("addon_id")
            quantity = int(item.get("quantity", 1))
            addon = get_object_or_404(AddOnService.objects.prefetch_related('services'), id=addon_id)

            if not addon.is_available_for_services(service_ids):
                return Response(
                    {
                        "error": (
                            f"Add-on '{addon.name}' is not available for the selected service(s)."
                        )
                    },
                    status=400,
                )

            SubmissionAddOn.objects.update_or_create(
                submission=submission,
                addon=addon,
                defaults={"quantity": quantity},
            )

        total = SubmissionAddOn.objects.filter(submission=submission).aggregate(
            total=Sum(F("addon__base_price") * F("quantity"))
        )["total"] or Decimal("0.00")

        submission.total_addons_price = total
        submission.save()

        serializer = SubmissionAddOnSerializer(submission.submission_addons.all(), many=True)
        return Response({
            "message": "Add-ons added/updated successfully",
            "total_addons_price": str(submission.total_addons_price),
            "addons": serializer.data
        })

    def delete(self, request, submission_id):
        addon_ids = request.data.get("addon_ids", [])
        if not addon_ids:
            return Response({"error": "addon_ids list is required"}, status=400)

        submission = get_object_or_404(CustomerSubmission, id=submission_id)

        SubmissionAddOn.objects.filter(submission=submission, addon_id__in=addon_ids).delete()

        # Recalculate total
        total = SubmissionAddOn.objects.filter(submission=submission).aggregate(
            total=Sum(F("addon__base_price") * F("quantity"))
        )["total"] or Decimal("0.00")

        submission.total_addons_price = total
        submission.save()

        serializer = SubmissionAddOnSerializer(submission.submission_addons.all(), many=True)
        return Response({
            "message": "Add-ons removed successfully",
            "total_addons_price": str(submission.total_addons_price),
            "addons": serializer.data
        })



class DeclineSubmissionView(APIView):
    """
    Endpoint to decline a submission
    """
    permission_classes = [AllowAny]

    def post(self, request, submission_id):
        submission = get_object_or_404(CustomerSubmission, id=submission_id)

        if submission.status == "declined":
            return Response(
                {"message": "Submission is already declined."},
                status=status.HTTP_400_BAD_REQUEST
            )

        submission.status = "declined"
        submission.declined_at = timezone.now()
        submission.save(update_fields=["status", "declined_at"])        
        create_or_update_ghl_contact(submission,is_declined=True)

        return Response(
            {
                "message": f"Submission {submission_id} has been declined.",
                "submission_id": str(submission.id),
                "status": submission.status,
            },
            status=status.HTTP_200_OK,
        )


class UpdateSubmissionBidInPersonView(APIView):
    """Admin endpoint to directly set submission.is_bid_in_person."""
    permission_classes = [IsAdminPermission]

    def patch(self, request, submission_id):
        """
        Request body:
        {
            "is_bid_in_person": true
        }
        """
        submission = get_object_or_404(CustomerSubmission, id=submission_id)
        if "is_bid_in_person" not in request.data:
            return Response(
                {"error": "is_bid_in_person is required"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        value = request.data.get("is_bid_in_person")
        if not isinstance(value, bool):
            return Response(
                {"error": "is_bid_in_person must be true or false"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        submission.is_bid_in_person = value
        submission.last_edited_at = timezone.now()
        submission.edited_by = (
            request.data.get("edited_by")
            or (request.user.username if hasattr(request.user, "username") else "admin")
        )
        submission.save(update_fields=["is_bid_in_person", "last_edited_at", "edited_by", "updated_at"])

        return Response(
            {
                "message": "is_bid_in_person updated successfully",
                "submission_id": str(submission.id),
                "is_bid_in_person": submission.is_bid_in_person,
            },
            status=status.HTTP_200_OK,
        )


class SoftDeleteSubmissionView(APIView):
    """
    Admin-only soft delete: hides the submission from lists, detail, and booking
    resolution while keeping the row and related data in the database.
    """
    permission_classes = [IsAdminPermission]

    def delete(self, request, submission_id):
        submission = get_object_or_404(CustomerSubmission, id=submission_id)

        if submission.is_deleted:
            return Response(
                {"error": "Submission is already deleted."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        deleted_by = None
        if hasattr(request, "data") and isinstance(request.data, dict):
            deleted_by = request.data.get("deleted_by")
        if not deleted_by and request.user.is_authenticated:
            deleted_by = getattr(request.user, "username", None) or getattr(
                request.user, "email", None
            )

        submission.soft_delete(deleted_by=deleted_by)

        return Response(
            {
                "message": "Submission deleted successfully.",
                "submission_id": str(submission.id),
                "deleted_at": submission.deleted_at.isoformat(),
                "deleted_by": submission.deleted_by,
            },
            status=status.HTTP_200_OK,
        )


class UpdatePackagePriceView(APIView):
    """Admin endpoint to override price for a specific package quote"""
    permission_classes = [IsAdminPermission]
    
    def patch(self, request, quote_id):
        """
        Update admin override price for a specific package quote.
        
        Request body:
        {
            "admin_override_price": 1500.00  # or null to remove override
        }
        """
        quote = get_object_or_404(CustomerPackageQuote, id=quote_id)
        
        new_price = request.data.get('admin_override_price')
        edited_by = request.data.get('edited_by', request.user.username if hasattr(request.user, 'username') else 'admin')
        
        try:
            with transaction.atomic():
                if new_price is None or new_price == '':
                    # Remove override - use calculated price
                    quote.admin_override_price = None
                    quote.admin_override_set_at = None
                    quote.admin_override_set_by = None
                else:
                    quote.admin_override_price = Decimal(str(new_price))
                    quote.admin_override_set_at = timezone.now()
                    quote.admin_override_set_by = edited_by
                
                quote.save()

                # Keep the per-service total in sync when the selected package is overridden
                if quote.is_selected:
                    selection = quote.service_selection
                    selection.final_total_price = quote.effective_total_price
                    selection.save(update_fields=['final_total_price'])

                # Recalculate submission totals since package price changed
                submission = quote.service_selection.submission
                
                # Reuse the calculation method from SubmitFinalQuoteView
                submit_view = SubmitFinalQuoteView()
                submit_view._calculate_final_totals_new(submission)
                
                return Response({
                    'message': 'Package price updated successfully',
                    'quote_id': str(quote.id),
                    'package_name': quote.package.name,
                    'service_name': quote.service_selection.service.name,
                    'original_total_price': float(quote.total_price),
                    'admin_override_price': float(quote.admin_override_price) if quote.admin_override_price else None,
                    'effective_total_price': float(quote.effective_total_price),
                    'submission_final_total': float(submission.final_total),
                    'service_selection_id': str(quote.service_selection.id)
                }, status=status.HTTP_200_OK)
        
        except Exception as e:
            return Response({
                'error': str(e)
            }, status=status.HTTP_400_BAD_REQUEST)





# ✅ List all active & valid coupons
class CouponListView(generics.ListAPIView):
    serializer_class = CouponSerializer
    permission_classes = [AllowAny]

    def get_queryset(self):
        return Coupon.objects.filter(is_active=True).order_by("-created_at")


# ✅ Get details of a single coupon by code
class CouponDetailView(APIView):
    permission_classes = [AllowAny]

    def get(self, request, code):
        try:
            coupon = Coupon.objects.get(code=code, is_active=True)
        except Coupon.DoesNotExist:
            return Response({"detail": "Coupon not found"}, status=status.HTTP_404_NOT_FOUND)

        serializer = CouponSerializer(coupon)
        return Response(serializer.data, status=status.HTTP_200_OK)


# ✅ Apply coupon to a specific submission
class ApplyCouponView(APIView):
    permission_classes = [AllowAny]

    def post(self, request):
        code = request.data.get("code")
        submission_id = request.data.get("submission_id")

        if not code or not submission_id:
            return Response(
                {"detail": "Code and submission_id are required"},
                status=status.HTTP_400_BAD_REQUEST
            )

        try:
            coupon = Coupon.objects.get(code=code, is_active=True)
        except Coupon.DoesNotExist:
            return Response({"detail": "Invalid coupon"}, status=status.HTTP_404_NOT_FOUND)

        if not coupon.is_valid():
            return Response({"detail": "Coupon is expired or inactive"}, status=status.HTTP_400_BAD_REQUEST)

        submission = get_object_or_404(CustomerSubmission, id=submission_id)
        submission.applied_coupon = coupon
        submission.save(update_fields=["applied_coupon", "updated_at"])
        recalculate_submission_totals(submission)

        pre_coupon_estimate = submission.final_total + submission.discounted_amount

        return Response({
            "original_amount": str(pre_coupon_estimate),
            "discounted_amount": str(submission.discounted_amount),
            "final_price": str(submission.final_total),
            "coupon": CouponSerializer(coupon).data,
            "submission_id": str(submission.id),
            "bundle_discount_amount": str(submission.bundle_discount_amount),
        }, status=status.HTTP_200_OK)


class RemoveCouponView(APIView):
    """Remove an applied coupon and recalculate final_total (bundle discount kept if applied)."""
    permission_classes = [AllowAny]

    def post(self, request, submission_id=None):
        sid = submission_id or request.data.get('submission_id')
        if not sid:
            return Response(
                {'detail': 'submission_id is required'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        submission = get_object_or_404(CustomerSubmission, id=sid)

        if submission.status == 'approved':
            return Response(
                {'error': 'Cannot change coupon on an approved submission.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not submission.applied_coupon_id and not submission.is_coupon_applied:
            return Response(
                {'message': 'No coupon was applied'},
                status=status.HTTP_200_OK,
            )

        submission.applied_coupon = None
        submission.is_coupon_applied = False
        submission.discounted_amount = Decimal('0.00')
        submission.save(
            update_fields=[
                'applied_coupon',
                'is_coupon_applied',
                'discounted_amount',
                'updated_at',
            ]
        )
        recalculate_submission_totals(submission)

        return Response({
            'message': 'Coupon removed successfully',
            'submission_id': str(submission.id),
            'final_total': str(submission.final_total),
            'discounted_amount': str(submission.discounted_amount),
            'is_coupon_applied': submission.is_coupon_applied,
            'bundle_discount_amount': str(submission.bundle_discount_amount),
        }, status=status.HTTP_200_OK)


# ✅ Get only global coupons
class GlobalCouponListView(generics.ListAPIView):
    """View to fetch only global coupons - accessible by anyone"""
    serializer_class = CouponSerializer
    permission_classes = [AllowAny]

    def get_queryset(self):
        return Coupon.objects.filter(
            is_global=True,
            is_active=True
        ).order_by("-created_at")


class AvailableBundlesView(APIView):
    """List bundles that exactly match the submission's selected services."""
    permission_classes = [AllowAny]

    def _build_response(self, submission):
        pricing_ready = submission_pricing_ready(submission)
        matching = find_matching_bundles(submission)
        service_ids = sorted(get_submission_service_ids(submission))

        bundles = []
        if pricing_ready and matching:
            services_total = compute_services_total(submission)
            bundles = [
                build_bundle_preview(submission, bundle, services_total)
                for bundle in matching
            ]
            bundles.sort(
                key=lambda item: Decimal(item['bundle_discount_amount']),
                reverse=True,
            )

        potential_bundles = []
        if matching and not pricing_ready:
            potential_bundles = [
                {
                    'bundle_id': str(bundle.id),
                    'name': bundle.name,
                    'description': bundle.description,
                    'discount_type': bundle.discount_type,
                    'discount_percentage': (
                        str(bundle.discount_percentage)
                        if bundle.discount_percentage is not None else None
                    ),
                    'discount_fixed': (
                        str(bundle.discount_fixed)
                        if bundle.discount_fixed is not None else None
                    ),
                }
                for bundle in matching
            ]

        return {
            'submission_id': str(submission.id),
            'status': submission.status,
            'pricing_ready': pricing_ready,
            'selected_service_count': len(service_ids),
            'selected_service_ids': [str(sid) for sid in service_ids],
            'available_bundles': bundles,
            'potential_bundles': potential_bundles,
            'applied_bundle_id': (
                str(submission.applied_bundle_id) if submission.applied_bundle_id else None
            ),
            'is_bundle_applied': submission.is_bundle_applied,
            'pricing_ready_hint': (
                None
                if pricing_ready
                else (
                    'Package selections are not saved on the server yet. Call '
                    'POST /api/quote/{submission_id}/select-packages/ first, or POST '
                    'to this endpoint with selected_packages in the body.'
                )
            ),
        }

    def get(self, request, submission_id):
        submission = get_object_or_404(CustomerSubmission, id=submission_id)
        return Response(self._build_response(submission))

    def post(self, request, submission_id):
        """
        Optional: include selected_packages to persist package picks, then return bundles.
        Use this when the Review step holds package choices only in frontend state.
        """
        submission = get_object_or_404(CustomerSubmission, id=submission_id)
        selected_packages = request.data.get('selected_packages', [])

        if selected_packages:
            if submission.status in ('approved', 'declined', 'expired'):
                return Response(
                    {'error': f'Cannot update packages for a {submission.status} submission.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            try:
                with transaction.atomic():
                    sync_package_selections(submission, selected_packages)
                submission.refresh_from_db()
            except ValueError as exc:
                return Response({'error': str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        return Response(self._build_response(submission))


class ApplyBundleView(APIView):
    """Opt-in: apply a matching bundle discount to the submission."""
    permission_classes = [AllowAny]

    def post(self, request, submission_id):
        submission = get_object_or_404(CustomerSubmission, id=submission_id)
        serializer = ApplyBundleSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        if submission.status == 'approved':
            return Response(
                {'error': 'Cannot change bundle on an approved submission.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        selected_packages = serializer.validated_data.get('selected_packages')
        if selected_packages:
            try:
                with transaction.atomic():
                    sync_package_selections(submission, selected_packages)
                submission.refresh_from_db()
            except ValueError as exc:
                return Response({'error': str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        if not submission_pricing_ready(submission):
            return Response(
                {'error': 'Select a package for each service before applying a bundle.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        bundle = get_object_or_404(
            ServiceBundle,
            id=serializer.validated_data['bundle_id'],
            is_active=True,
        )

        service_ids = get_submission_service_ids(submission)
        if not bundle_matches_submission(bundle, service_ids):
            return Response(
                {'error': 'This bundle does not match the selected services.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        submission.applied_bundle = bundle
        submission.is_bundle_applied = True
        submission.save(update_fields=['applied_bundle', 'is_bundle_applied', 'updated_at'])
        recalculate_submission_totals(submission)

        services_total = compute_services_total(submission)
        preview = build_bundle_preview(submission, bundle, services_total)

        return Response({
            'message': 'Bundle applied successfully',
            'submission_id': str(submission.id),
            'bundle': preview,
            'final_total': str(submission.final_total),
            'bundle_discount_amount': str(submission.bundle_discount_amount),
            'discounted_amount': str(submission.discounted_amount),
        })


class RemoveBundleView(APIView):
    """Remove an applied bundle discount (keep à la carte pricing)."""
    permission_classes = [AllowAny]

    def post(self, request, submission_id):
        submission = get_object_or_404(CustomerSubmission, id=submission_id)

        if submission.status == 'approved':
            return Response(
                {'error': 'Cannot change bundle on an approved submission.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not submission.is_bundle_applied and not submission.applied_bundle_id:
            return Response(
                {'message': 'No bundle was applied'},
                status=status.HTTP_200_OK,
            )

        submission.applied_bundle = None
        submission.is_bundle_applied = False
        submission.bundle_discount_amount = Decimal('0.00')
        submission.save(
            update_fields=[
                'applied_bundle',
                'is_bundle_applied',
                'bundle_discount_amount',
                'updated_at',
            ]
        )
        recalculate_submission_totals(submission)

        return Response({
            'message': 'Bundle removed successfully',
            'submission_id': str(submission.id),
            'final_total': str(submission.final_total),
        })