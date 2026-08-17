# Guía de despliegue en Azure

El sistema es un contenedor sin estado con la base de datos externa, lo que lo hace
apto para Azure Container Apps sin modificaciones.

## 1. Base de datos

Dos opciones, ambas válidas:

**Azure Database for PostgreSQL Flexible Server**

```bash
az postgres flexible-server create \
  --resource-group <grupo> --name <servidor> \
  --admin-user adminreclamos --admin-password '<clave-segura>' \
  --tier Burstable --sku-name Standard_B1ms \
  --database-name reclamos --public-access 0.0.0.0
```

**Neon** (capa gratuita): funciona igual desde Azure; solo se copia la cadena de conexión.

La cadena debe usar el driver psycopg y SSL:

```
postgresql+psycopg://usuario:clave@servidor.postgres.database.azure.com/reclamos?sslmode=require
```

## 2. Registro de contenedores

```bash
az acr create --resource-group <grupo> --name <registro> --sku Basic
az acr build --registry <registro> --image reclamos:v1 .
```

`az acr build` compila en la nube: no se necesita Docker local.

## 3. Despliegue

```bash
az containerapp env create --name entorno-reclamos --resource-group <grupo> --location eastus

az containerapp create \
  --name sistema-reclamos --resource-group <grupo> \
  --environment entorno-reclamos \
  --image <registro>.azurecr.io/reclamos:v1 \
  --registry-server <registro>.azurecr.io \
  --target-port 8000 --ingress external \
  --min-replicas 1 --max-replicas 3 \
  --secrets google-key='<api-key>' db-url='<cadena-postgres>' \
  --env-vars LLM_PROVIDER=gemini \
             GOOGLE_API_KEY=secretref:google-key \
             DATABASE_URL=secretref:db-url
```

La URL pública se obtiene con:

```bash
az containerapp show --name sistema-reclamos --resource-group <grupo> \
  --query properties.configuration.ingress.fqdn -o tsv
```

## 4. Verificación

```bash
curl https://<fqdn>/api/health
```

Debe responder con el estado, el proveedor de modelo activo y el número de políticas indexadas.

## Consideraciones de producción

- **Secretos**: las credenciales se inyectan como secretos del Container App; nunca en la imagen
  ni en el repositorio. Para mayor rigor, Azure Key Vault con identidad administrada.
- **Escalado**: los agentes no guardan estado en el proceso, por lo que se puede escalar por réplicas.
  La única salvedad es el punto de control de casos pausados, que hoy vive en memoria: al escalar a
  más de una réplica debe migrarse al checkpointer respaldado en PostgreSQL.
- **Red**: restringir el acceso a la base de datos a la subred del entorno de contenedores.
- **Observabilidad**: las trazas ya se persisten en la base; para métricas de infraestructura,
  habilitar Azure Monitor sobre el Container App.
