# Build context: workspace root, filtered by Dockerfile.dockerignore.
FROM mcr.microsoft.com/dotnet/sdk:10.0 AS build
WORKDIR /src
COPY paperless-ngx/PaperlessAcl/src/ paperless-ngx/PaperlessAcl/src/
COPY ocr-service/src/OcrService.Infrastructure/Trust/EventTrust.cs ocr-service/src/OcrService.Infrastructure/Trust/EventTrust.cs
RUN dotnet publish paperless-ngx/PaperlessAcl/src/PaperlessAcl.Service/PaperlessAcl.Service.csproj \
    -c Release -o /app --nologo -p:EnableSourceControlManagerQueries=false -p:EnableSourceLink=false

FROM mcr.microsoft.com/dotnet/aspnet:10.0
WORKDIR /app
COPY --from=build /app .
COPY paperless-ngx/specs/ocr-migration-design/contracts/ /app/canonical-contracts/
ENV ASPNETCORE_URLS=http://+:8080
EXPOSE 8080
ENTRYPOINT ["dotnet", "PaperlessAcl.Service.dll"]
