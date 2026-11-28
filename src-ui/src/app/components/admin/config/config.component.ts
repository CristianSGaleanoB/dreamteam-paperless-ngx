import { AsyncPipe } from '@angular/common'
import { Component, OnDestroy, OnInit, inject } from '@angular/core'
import {
  AbstractControl,
  FormControl,
  FormGroup,
  FormsModule,
  ReactiveFormsModule,
} from '@angular/forms'
import { NgbNavModule } from '@ng-bootstrap/ng-bootstrap'
import { DirtyComponent, dirtyCheck } from '@ngneat/dirty-check-forms'
import { NgxBootstrapIconsModule } from 'ngx-bootstrap-icons'
import {
  BehaviorSubject,
  Observable,
  Subscription,
  first,
  takeUntil,
} from 'rxjs'
import {
  ConfigCategory,
  ConfigOption,
  ConfigOptionType,
  ConfigSection,
  PaperlessConfig,
  PaperlessConfigOptions,
} from 'src/app/data/paperless-config'
import { ConfigService } from 'src/app/services/config.service'
import { SettingsService } from 'src/app/services/settings.service'
import { ToastService } from 'src/app/services/toast.service'
import { v4 as uuidv4 } from 'uuid'
import { FileComponent } from '../../common/input/file/file.component'
import { NumberComponent } from '../../common/input/number/number.component'
import { PasswordComponent } from '../../common/input/password/password.component'
import { SelectComponent } from '../../common/input/select/select.component'
import { SwitchComponent } from '../../common/input/switch/switch.component'
import { TextComponent } from '../../common/input/text/text.component'
import { PageHeaderComponent } from '../../common/page-header/page-header.component'
import { LoadingComponentWithPermissions } from '../../loading-component/loading.component'

@Component({
  selector: 'pngx-config',
  templateUrl: './config.component.html',
  styleUrl: './config.component.scss',
  imports: [
    PageHeaderComponent,
    SelectComponent,
    SwitchComponent,
    TextComponent,
    NumberComponent,
    FileComponent,
    PasswordComponent,
    AsyncPipe,
    NgbNavModule,
    FormsModule,
    ReactiveFormsModule,
    NgxBootstrapIconsModule,
  ],
})
export class ConfigComponent
  extends LoadingComponentWithPermissions
  implements OnInit, OnDestroy, DirtyComponent
{
  private configService = inject(ConfigService)
  private toastService = inject(ToastService)
  private settingsService = inject(SettingsService)

  public readonly ConfigOptionType = ConfigOptionType
  public readonly ConfigSection = ConfigSection
  private pendingConfiguration: { body: string; operation: string }

  // generated dynamically
  public configForm = new FormGroup<Record<string, FormControl>>({})

  public errors = {}
  public externallyConfiguredVariables = new Set<string>()

  get optionCategories(): string[] {
    return Object.values(ConfigCategory)
  }

  getCategorySections(category: string): string[] {
    return [
      ...new Set(
        PaperlessConfigOptions.filter((o) => o.category === category).map(
          (o) => o.section ?? null // null means no section
        )
      ),
    ]
  }

  getCategoryOptions(category: string, section: string = null): ConfigOption[] {
    return PaperlessConfigOptions.filter(
      (o) => o.category === category && (o.section ?? null) === section
    )
  }

  initialConfig: PaperlessConfig
  store: BehaviorSubject<any>
  storeSub: Subscription
  isDirty$: Observable<boolean>

  constructor() {
    super()
    this.configForm.addControl('id', new FormControl())
    this.configForm.addControl(
      'remote_ocr_cloud_authorized',
      new FormControl(false)
    )
    PaperlessConfigOptions.forEach((option) => {
      this.configForm.addControl(option.key, new FormControl())
    })
  }

  ngOnInit(): void {
    for (const key of [
      'remote_ocr_engine',
      'remote_ocr_endpoint',
      'remote_ocr_api_key',
      'remote_ocr_mode',
    ]) {
      this.configForm
        .get(key)
        .valueChanges.pipe(takeUntil(this.unsubscribeNotifier))
        .subscribe(() => {
          this.configForm.get('remote_ocr_cloud_authorized').setValue(false)
        })
    }
    this.configService
      .getConfig()
      .pipe(takeUntil(this.unsubscribeNotifier))
      .subscribe({
        next: (config) => {
          this.loading.set(false)
          this.initialize(config)
        },
        error: (e) => {
          this.loading.set(false)
          this.toastService.showError($localize`Error retrieving config`, e)
        },
      })

    // validate JSON inputs
    PaperlessConfigOptions.filter(
      (o) => o.type === ConfigOptionType.JSON
    ).forEach((option) => {
      this.configForm
        .get(option.key)
        .addValidators((control: AbstractControl) => {
          if (!control.value || control.value.toString().length === 0)
            return null
          try {
            JSON.parse(control.value)
          } catch (e) {
            return [
              {
                user_args: e,
              },
            ]
          }
          return null
        })
      this.configForm.get(option.key).statusChanges.subscribe((status) => {
        this.errors[option.key] =
          status === 'INVALID' ? $localize`Invalid JSON` : null
      })
      this.configForm.get(option.key).updateValueAndValidity()
    })
  }

  ngOnDestroy(): void {
    this.unsubscribeNotifier.next(true)
    this.unsubscribeNotifier.complete()
  }

  private initialize(config: PaperlessConfig) {
    if (config.remote_ocr_service_status?.enabled) {
      config.remote_ocr_cloud_authorized = Boolean(
        config.remote_ocr_service_status.authorized &&
        config.remote_ocr_service_status.synchronized
      )
    }
    this.errors = {}
    this.externallyConfiguredVariables = new Set(
      config.externally_configured_variables ?? []
    )
    if (!this.store) {
      this.store = new BehaviorSubject(config)

      this.store
        .asObservable()
        .pipe(takeUntil(this.unsubscribeNotifier))
        .subscribe((state) => {
          this.configForm.patchValue(state, { emitEvent: false })
          this.configForm.updateValueAndValidity()
        })

      this.isDirty$ = dirtyCheck(this.configForm, this.store.asObservable(), {
        excludeKeys: [
          'externally_configured_variables',
          'remote_ocr_service_status',
          'remote_ocr_service_configuration',
          ...(!config.remote_ocr_service_status?.enabled
            ? ['remote_ocr_cloud_authorized']
            : []),
        ],
      })
    }
    this.configForm.patchValue(config, { emitEvent: false })
    this.configForm.updateValueAndValidity()

    this.initialConfig = config
  }

  getDocsUrl(key: string) {
    return `https://docs.paperless-ngx.com/configuration/#${key}`
  }

  public saveConfig() {
    const config = { ...this.configForm.value } as PaperlessConfig
    if (this.initialConfig?.remote_ocr_service_status?.enabled) {
      config.remote_ocr_configuration_revision =
        this.initialConfig.remote_ocr_service_status.revision ?? 0
      const body = JSON.stringify(config)
      if (this.pendingConfiguration?.body !== body) {
        this.pendingConfiguration = { body, operation: uuidv4() }
      }
      config.remote_ocr_configuration_operation =
        this.pendingConfiguration.operation
    }
    this.loading.set(true)
    this.configService
      .saveConfig(config)
      .pipe(takeUntil(this.unsubscribeNotifier), first())
      .subscribe({
        next: (config) => {
          this.loading.set(false)
          this.initialize(config)
          this.store.next(config)
          this.settingsService.initializeSettings().subscribe()
          this.pendingConfiguration = undefined
          this.toastService.showInfo($localize`Configuration updated`)
        },
        error: (e) => {
          this.loading.set(false)
          this.errors = e.error ?? {}
          this.toastService.showError(
            $localize`An error occurred updating configuration`,
            e
          )
        },
      })
  }

  public discardChanges() {
    this.errors = {}
    this.pendingConfiguration = undefined
    this.configForm.reset(this.initialConfig, { emitEvent: false })
    this.configForm.updateValueAndValidity()
  }

  public uploadFile(file: File, key: string) {
    this.loading.set(true)
    this.configService
      .uploadFile(file, this.configForm.value['id'], key)
      .pipe(takeUntil(this.unsubscribeNotifier), first())
      .subscribe({
        next: (config) => {
          this.loading.set(false)
          this.initialize(config)
          this.store.next(config)
          this.settingsService.initializeSettings().subscribe()
          this.toastService.showInfo($localize`File successfully updated`)
        },
        error: (e) => {
          this.loading.set(false)
          this.toastService.showError(
            $localize`An error occurred uploading file`,
            e
          )
        },
      })
  }

  public isSet(key: string): boolean {
    return this.configForm.get(key).value != null
  }

  public isExternallyConfigured(configKey: string): boolean {
    return this.externallyConfiguredVariables.has(configKey)
  }

  public resetOption(key: string) {
    this.configForm.get(key).setValue(null)
  }
}
