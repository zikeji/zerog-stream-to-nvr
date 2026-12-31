module.exports = ({ profiles, onvif }) => {
    if (process.env.TRACKS !== 'audio')
        return;

    const source = { attributes: { token: 'audio_src_token' }, Channels: 1 };
    const sourceConfiguration = {
        attributes: { token: 'audio_src_config_token' },
        Name: 'AudioSource',
        UseCount: 1,
        SourceToken: 'audio_src_token'
    };
    const encoderConfiguration = {
        attributes: { token: 'audio_encoder_config_token' },
        Name: 'AudioEncoder',
        UseCount: 1,
        Encoding: 'AAC',
        Bitrate: 32,
        SampleRate: 16,
        SessionTimeout: 'PT1000S'
    };

    profiles.forEach(({ VideoEncoderConfiguration, ...profile }, index) => {
        profiles[index] = {
            ...profile,
            AudioSourceConfiguration: sourceConfiguration,
            VideoEncoderConfiguration,
            AudioEncoderConfiguration: encoderConfiguration
        };
    });

    Object.assign(onvif.MediaService.Media, {
        GetAudioSources: () => ({ AudioSources: [source] }),
        GetAudioSourceConfigurations: () => ({ Configurations: [sourceConfiguration] }),
        GetAudioEncoderConfigurations: () => ({ Configurations: [encoderConfiguration] }),
        GetAudioEncoderConfiguration: () => ({ Configuration: encoderConfiguration }),
        GetAudioEncoderConfigurationOptions: () => ({
            Options: { Options: [{ Encoding: 'AAC', BitrateList: { Items: [32] }, SampleRateList: { Items: [16] } }] }
        })
    });
};
