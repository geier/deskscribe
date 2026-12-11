#import <Foundation/Foundation.h>

NS_ASSUME_NONNULL_BEGIN

@interface NativeONNXBridge : NSObject

@property(nonatomic, readonly) NSArray<NSString *> *encoderInputNames;
@property(nonatomic, readonly) NSArray<NSString *> *encoderOutputNames;
@property(nonatomic, readonly) NSArray<NSString *> *decoderInputNames;
@property(nonatomic, readonly) NSArray<NSString *> *decoderOutputNames;
@property(nonatomic, readonly) NSArray<NSNumber *> *decoderState1Shape;
@property(nonatomic, readonly) NSArray<NSNumber *> *decoderState2Shape;

- (nullable instancetype)initWithModelDirectory:(NSURL *)modelDirectory error:(NSError **)error;
- (nullable NSData *)runEncoderWithFeatures:(NSData *)features featureLength:(int64_t)featureLength encodedLength:(int64_t *)encodedLength outputShape:(NSArray<NSNumber *> *_Nullable *_Nullable)outputShape error:(NSError **)error;
- (nullable NSData *)runDecoderWithEncoderFrame:(NSData *)encoderFrame target:(int64_t)target state1:(NSData *)state1 state2:(NSData *)state2 outputState1:(NSData *_Nullable *_Nullable)outputState1 outputState2:(NSData *_Nullable *_Nullable)outputState2 error:(NSError **)error;

@end

typedef NS_ENUM(NSInteger, NativeONNXTensorType) {
    NativeONNXTensorTypeFloat = 1,
    NativeONNXTensorTypeInt64 = 2,
};

/// A dense CPU tensor passed to or returned from a `NativeONNXSession`.
@interface NativeONNXTensor : NSObject

@property(nonatomic, readonly) NSData *data;
@property(nonatomic, readonly) NSArray<NSNumber *> *shape;
@property(nonatomic, readonly) NativeONNXTensorType type;

- (instancetype)initWithData:(NSData *)data shape:(NSArray<NSNumber *> *)shape type:(NativeONNXTensorType)type;
+ (instancetype)floatTensorWithData:(NSData *)data shape:(NSArray<NSNumber *> *)shape;
+ (instancetype)int64TensorWithData:(NSData *)data shape:(NSArray<NSNumber *> *)shape;

@end

/// A general ONNX Runtime session that runs a graph by input and output names.
@interface NativeONNXSession : NSObject

@property(nonatomic, readonly) NSArray<NSString *> *inputNames;
@property(nonatomic, readonly) NSArray<NSString *> *outputNames;

- (nullable instancetype)initWithModelURL:(NSURL *)modelURL error:(NSError **)error;
- (nullable NSDictionary<NSString *, NativeONNXTensor *> *)runWithInputs:(NSDictionary<NSString *, NativeONNXTensor *> *)inputs
                                                             outputNames:(NSArray<NSString *> *)outputNames
                                                                   error:(NSError **)error;

@end

NS_ASSUME_NONNULL_END
