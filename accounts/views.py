from rest_framework import status
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework_simplejwt.views import TokenObtainPairView, TokenRefreshView

from accounts.serializers import (
    CustomerRegistrationSerializer,
    OwnerRegistrationSerializer,
    PasswordResetConfirmSerializer,
    PasswordResetRequestSerializer,
    UserMeSerializer,
    UserMeUpdateSerializer,
)
from accounts.services import CustomerRegistrationService, PasswordResetService
from app.schemas.accounts import (
    customer_registration_schema,
    owner_registration_schema,
    password_reset_confirm_schema,
    password_reset_request_schema,
    token_obtain_pair_schema,
    token_refresh_schema,
    user_me_retrieve_schema,
    user_me_update_schema,
)


class LoginView(TokenObtainPairView):
    @token_obtain_pair_schema
    def post(self, request, *args, **kwargs):
        return super().post(request, *args, **kwargs)


class TokenRefreshDocumentedView(TokenRefreshView):
    @token_refresh_schema
    def post(self, request, *args, **kwargs):
        return super().post(request, *args, **kwargs)


class OwnerRegistrationView(APIView):
    permission_classes = [AllowAny]

    @owner_registration_schema
    def post(self, request):
        serializer = OwnerRegistrationSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(
            {"message": "Owner and Company created sucessfully."},
            status=status.HTTP_201_CREATED,
        )


class CustomerRegistrationView(APIView):
    permission_classes = [AllowAny]

    @customer_registration_schema
    def post(self, request):
        serializer = CustomerRegistrationSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        CustomerRegistrationService.register_customer(
            email=serializer.validated_data["email"],
            full_name=serializer.validated_data["full_name"],
            phone=serializer.validated_data.get("phone", ""),
            password=serializer.validated_data["password"],
        )
        return Response(
            {"message": "Customer created successfully."},
            status=status.HTTP_201_CREATED,
        )


class UserMeView(APIView):
    permission_classes = [IsAuthenticated]

    @user_me_retrieve_schema
    def get(self, request):
        serializer = UserMeSerializer(request.user)
        return Response(serializer.data)

    @user_me_update_schema
    def patch(self, request):
        serializer = UserMeUpdateSerializer(
            request.user, data=request.data, partial=True
        )
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data)


class PasswordResetRequestView(APIView):
    permission_classes = [AllowAny]

    @password_reset_request_schema
    def post(self, request):
        serializer = PasswordResetRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        PasswordResetService.request_reset(email=serializer.validated_data["email"])
        return Response(
            {"message": "Se o e-mail existir, um link foi enviado."},
            status=status.HTTP_200_OK,
        )


class PasswordResetConfirmView(APIView):
    permission_classes = [AllowAny]

    @password_reset_confirm_schema
    def post(self, request):
        serializer = PasswordResetConfirmSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        success = PasswordResetService.confirm_reset(
            uidb64=serializer.validated_data["uidb64"],
            token=serializer.validated_data["token"],
            new_password=serializer.validated_data["new_password"],
        )
        if not success:
            raise ValidationError({"token": "Token ou usuário inválido."})
        return Response(
            {"message": "Senha redefinida com sucesso."},
            status=status.HTTP_200_OK,
        )
